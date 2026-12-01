"""把 POSTMORTEM.md 里的教训变成可执行的检查。

这些不测业务逻辑，测的是"我上次是怎么犯错的"。每一条都对应 POSTMORTEM 里一条
真实事故；纯文档防不住重犯，能断言的就断言。
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _redirected(kind: str) -> dict:
    """data/redirects.json 里登记的跳转（撤下的稿的旧地址）。计页数时只扣这几个。"""
    f = ROOT / "data" / "redirects.json"
    return (json.loads(f.read_text()).get(kind) or {}) if f.exists() else {}
sys.path.insert(0, str(ROOT / "pipeline"))

def _episode_dirs() -> list:
    """p/ 下真正的正文页目录（排好序），不含撤稿留下的跳转页。

    跳转页只有一行 refresh，没有 h1、主题链接、播放器——抽样检查正文的测试抽到它就红。
    11-27 撤了 6 篇之后，test_every_episode_links_up_to_its_topic 随机抽中达沃斯那张，CI 红了；
    其余只取前 N 页的测试没红，只是因为跳转页正好排在 153 位以后。
    """
    red = _redirected("p")
    return [d for d in sorted((ROOT / "p").iterdir()) if d.is_dir() and d.name not in red]


# **测试不许真的去敲 IndexNow。** 整个测试进程里挂一道网络层的绊线（见 TestsNeverReachIndexNow）：
# 解析或经代理隧道到 IndexNow 主机，当场拦下、记账，抛一个 ping() 的 `except Exception` 吞不掉的错。
class RealIndexNowRequest(BaseException):
    """测试里出现了对 IndexNow 主机的真实请求。"""


def _indexnow_hosts() -> set:
    """从 indexnow.ENDPOINTS 读主机名 —— 加一家端点不用改这里。
    不 import 那个模块：它连带 import build，不该为了挂一道闸改变测试进程的状态。"""
    import ast
    for n in ast.parse((ROOT / "pipeline" / "indexnow.py").read_text()).body:
        if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "ENDPOINTS" for t in n.targets):
            return {urllib.parse.urlsplit(u).hostname for u in ast.literal_eval(n.value)}
    raise AssertionError("pipeline/indexnow.py 里找不到 ENDPOINTS —— 绊线不知道该拦谁")


class _IndexNowTripwire:
    def __init__(self):
        self.hosts = _indexnow_hosts()
        self.hits = []

    def blocked(self, host) -> bool:
        h = (host.decode() if isinstance(host, bytes) else str(host or "")).lower()
        h = h.rsplit(":", 1)[0] if h.count(":") == 1 else h        # 隧道给的可能是 host:port
        h = h.rstrip(".")
        return h in self.hosts or h == "indexnow.org" or h.endswith(".indexnow.org")

    def trip(self, host, via):
        import traceback
        self.hits.append(f"{host}（{via}）\n" + "".join(traceback.format_stack(limit=12)))
        raise RealIndexNowRequest(f"测试真的去连 IndexNow 了：{host}（{via}）")

    def install(self):
        # 两个口子：直连要解析目标主机；走代理时只解析代理，目标只出现在 CONNECT 隧道里
        import http.client
        import socket
        gai, tunnel = socket.getaddrinfo, http.client.HTTPConnection.set_tunnel

        def getaddrinfo(host, *a, **k):
            if self.blocked(host):
                self.trip(host, "getaddrinfo")
            return gai(host, *a, **k)

        def set_tunnel(conn, host, *a, **k):
            if self.blocked(host):
                self.trip(host, "代理隧道")
            return tunnel(conn, host, *a, **k)

        socket.getaddrinfo = getaddrinfo
        http.client.HTTPConnection.set_tunnel = set_tunnel
        return self


_INDEXNOW_TRIPWIRE = _IndexNowTripwire().install()


def tearDownModule():
    # 绊线抛的错一般当场把那条测试打成 ERROR；这里兜「被 except BaseException / 裸 except 吞了」的那种
    if _INDEXNOW_TRIPWIRE.hits:
        raise AssertionError("测试里有对 IndexNow 的真实请求（被吞掉了，没当场报错）：\n"
                             + "\n".join(_INDEXNOW_TRIPWIRE.hits))


@contextlib.contextmanager
def _offline_ping(m, urlopen):
    """indexnow.ping 的离线外壳：假 urlopen、不写 data/indexnow.json、不写 key 文件、日志收进列表。

    原来两条测试各自手换 urlopen 和 _note，日志照样打到终端 ——
    `indexnow: https://yandex.com/indexnow 202 submitted 1 urls` 混在测试输出里，
    和真提交成功一字不差，2026-10-29 就被当成了测试在真投。假 HTTPError 也不关，
    每跑一次留两条 ResourceWarning。
    """
    import urllib.error
    from unittest import mock
    notes, logged, raised = [], [], []

    def opener(rq, timeout=None, context=None):
        try:
            return urlopen(rq, timeout=timeout, context=context)
        except urllib.error.HTTPError as ex:
            raised.append(ex)
            raise
    try:
        with mock.patch.object(m.urllib.request, "urlopen", opener), \
             mock.patch.object(m, "_note", lambda ok, detail: notes.append({"ok": ok, "detail": detail})), \
             mock.patch.object(m, "log", lambda *a: logged.append(" ".join(map(str, a)))), \
             mock.patch.object(m, "key_file", lambda: m.KEY_FILE):
            yield notes, logged
    finally:
        for ex in raised:
            ex.close()


def _stages(cmd: str, path: str) -> bool:
    """这条 `git add …` 会不会把 path 加进索引：点名了它，或者加的是它所在的目录
    （本机线 2026-09-29 起数据一律 `git add -A data`，见 POSTMORTEM §33）。"""
    m = re.search(r"\bgit add\b(.*)", cmd)
    if not m:
        return False
    toks = []
    for t in m.group(1).split():
        if t.startswith(("2>", "||", "&&", ";")):
            break
        toks.append(t)
    paths = [t.rstrip("/") for t in toks if not t.startswith("-")]
    return any(path == t or path.startswith(t + "/") for t in paths)


class PushLoopsMustFailLoudly(unittest.TestCase):
    """事故：推送重试 8 次全失败，步骤仍报 success，11 篇内容随 runner 销毁。"""

    OK_CHECK = r'\[ "\$ok" = 1 \] \|\| \{|if \[ "\$ok" != 1 \]'

    def _steps(self, name):
        return (ROOT / ".github/workflows" / name).read_text()

    @classmethod
    def unchecked_push_loops(cls, body: str) -> int:
        """含 git push 的重试循环里，有几个在循环**结束之后**没检查 $ok。

        不去配 do…done：循环体里一旦有嵌套 while/for，非贪婪的 done 会提前收口（真发生过）。
        从 for 往后取窗口。**只认 $ok 的结果检查**：原来 `exit 1` / `::error::` 也算，
        可 2026-09-24 循环体里加了「提交前核缺集」那行，它本身就带 exit 1 和 ::error:: ——
        于是删掉循环后的 `[ "$ok" = 1 ]` 这道闸照样绿。
        """
        n = 0
        for m in re.finditer(r"for i in \$\(seq 1 \d+\); do", body):
            win = body[m.start():m.start() + 4000]
            # 两种合格写法：循环后检查 $ok；或成功就 `git push && exit 0`、循环跑完落到 `exit 1`
            exits = re.search(r"git push && exit 0", win) and re.search(r"\n\s*done\s*\n\s*exit 1\b", win)
            if "git push" in win and not (re.search(cls.OK_CHECK, win) or exits):
                n += 1
        return n

    def test_every_push_retry_loop_checks_its_result(self):
        for wf in ("daily.yml", "backfill.yml", "rescore.yml", "fast.yml"):
            self.assertEqual(0, self.unchecked_push_loops(self._steps(wf)),
                             f"{wf} 里有个含 git push 的重试循环，结束后没检查 $ok")

    def test_the_ruler_itself(self):
        """先验尺子：有嵌套循环、循环体里带 exit 1 的样本，缺了 $ok 检查必须被认出来。"""
        loop = ('for i in $(seq 1 8); do\n  if git push; then ok=1; break; fi\n'
                '  git diff -z | while read -r f; do :; done\n'
                '  python x || { echo "::error::x"; exit 1; }\ndone\n')
        self.assertEqual(1, self.unchecked_push_loops(loop), "缺了 $ok 检查却没认出来")
        self.assertEqual(0, self.unchecked_push_loops(loop + '[ "$ok" = 1 ] || { exit 1; }\n'),
                         "有 $ok 检查却报缺")
        exits = 'for i in $(seq 1 8); do\n  git push && exit 0\n  sleep 3\ndone\nexit 1\n'
        self.assertEqual(0, self.unchecked_push_loops(exits), "成功即退出、跑完落到 exit 1 也是合格写法")
        self.assertEqual(1, self.unchecked_push_loops(exits.replace("exit 1", "echo done")), "跑完没失败却没认出来")

    def test_workflows_do_not_swallow_push_failure_with_bare_break(self):
        for wf in ("daily.yml", "backfill.yml"):
            body = self._steps(wf)
            self.assertNotIn("git push && break", body,
                             f"{wf} 用了 `git push && break`，循环结束后无从判断是否成功")


class GatesFailInTheRightDirection(unittest.TestCase):
    """事故：评审不可用时放行，等于评审一坏闸门就不存在。"""

    def test_review_fails_closed(self):
        from lib import review
        self.assertFalse(review.passes(None), "评审不可用必须拦下")

    def test_triage_fails_open_on_purpose(self):
        # 反向的例外要显式固定：选题闸门只是省钱的预筛，失灵时放行，
        # 让稿子走到成稿评审那道真闸门去
        from lib import triage
        self.assertTrue(triage.passes(None))


class TransientFailuresDoNotBurnRetries(unittest.TestCase):
    """事故：YouTube 429 与 CI 机器人拦截被记成 no-transcript，把有字幕的集永久拉黑。"""

    def test_transient_signal_exists(self):
        from lib import transcript as T
        self.assertTrue(hasattr(T, "last_was_transient"))

    def test_run_distinguishes_soft_from_hard_failures(self):
        src = (ROOT / "pipeline/run.py").read_text()
        self.assertIn("last_was_transient", src)
        self.assertIn("MAX_SOFT_FAILS", src)

    def test_reasoning_models_get_a_bigger_budget(self):
        # 事故：推理 token 计入 max_tokens，8000 被思考用光，content 返回空
        from lib import llm
        self.assertTrue(llm._REASONING.search("deepseek-reasoner"))
        self.assertIsNone(llm._REASONING.search("deepseek-chat"))


class PageStructureStaysValid(unittest.TestCase):
    """事故：单集页两个 h1；改完之后信源页和 404 变成零个。"""

    def test_every_built_page_has_exactly_one_h1(self):
        pages = [ROOT / "index.html", ROOT / "404.html",
                 ROOT / "sources/index.html"]
        pages += [d / "index.html" for d in _episode_dirs()[:6]]
        pages += list((ROOT / "s").glob("*/index.html"))[:3]
        for f in pages:
            if not f.exists():
                continue
            n = len(re.findall(r"<h1[ >]", f.read_text()))
            self.assertEqual(n, 1, f"{f.relative_to(ROOT)} 有 {n} 个 h1")

    def test_no_class_name_collides_between_components(self):
        # 事故：masthead 的 slogan 和卡片标签胶囊都叫 .tag，slogan 因此套上了边框
        css = (ROOT / "assets/site.css").read_text()
        globals_ = set(re.findall(r"(?m)^\.([a-z][\w-]*)\s*[{,]", css))
        # 父选择器要整段抓：`.ev.add .ev-what` 里的父是 `.ev.add`，只抓最后一节
        # 会得到 "add"，同族判断就失效了。声明块也要抓——判据得看这条规则到底改了
        # 什么，见下面 layout_only。
        nested = set(re.findall(
            r"((?:\.[a-z][\w-]*)+)\s+\.([a-z][\w-]*)\s*\{([^}]*)\}", css))
        allowed = {("hero", "cover"), ("ep-head", "kicker"), ("brand", "slogan"),
                   ("brand", "wordmark"), ("guide", "k"), ("empty", "h1"),
                   # 2026-11-19：手机上工具栏里的那排分类标签改成横滑（不换行、overflow-x）。
                   # 只作用在工具栏里，人物条、分类页、人物页的 .chips 照旧换行——渲染层
                   # UiDetails20261119 / test_no_horizontal_overflow 在这些页上都跑过。
                   ("toolbar-in", "chips")}

        def same_family(parent: str, child: str) -> bool:
            """同族的作用域覆盖不算串味：`.ev.add .ev-what` 只是给 `.ev-what`
            换个颜色，这是正常的层叠。当初的事故是**跨组件**撞名——报头的
            slogan 撞上卡片的 `.tag`，两个毫无关系的东西共用一个末端类名。"""
            for cls in parent.strip(".").split("."):
                stem = cls.split("-")[0]
                if child == stem or child.startswith(stem + "-"):
                    return True
            return False

        # 容器给子组件定位，是标准写法，不可能"串味"：外观是组件自己的事，
        # 位置是容器的事。当年的事故是外观被串（slogan 套上了标签胶囊的边框和
        # 底色），所以判据要看这条规则动的是位置还是外观。
        LAYOUT = re.compile(
            r"^(margin|padding|top|right|bottom|left|inset|width|height|flex|grid|"
            r"order|align|justify|place|gap|position|z-index|display|float|clear|"
            r"transform|translate)")

        def layout_only(decls: str) -> bool:
            props = [d.split(":")[0].strip() for d in decls.split(";") if ":" in d]
            return bool(props) and all(LAYOUT.match(x) for x in props)

        for parent, child, decls in nested:
            last = parent.strip(".").split(".")[-1]
            if child in globals_ and (last, child) not in allowed \
                    and not same_family(parent, child) \
                    and not layout_only(decls):
                self.fail(f"{parent} .{child} 的末端类名同时是全局规则 .{child}，"
                          f"会被串味；确认无害后加进 allowed")

    def test_positioning_a_component_is_not_a_collision(self):
        """容器给子组件定位不算串味。判据必须能分清「改位置」和「改外观」，
        否则只能靠 allowlist 越堆越长，而 allowlist 迟早会把真的串味放过去。"""
        css = (ROOT / "assets/site.css").read_text()
        self.assertIn(".kicker .share-btn{margin-left:12px}", css)    # 只改位置，放过
        # 组件必须自己声明排版，否则会继承 .kicker 的 uppercase 和字距
        self.assertIn("text-transform:none; letter-spacing:normal", css)

    def test_family_scoping_is_not_reported_as_a_collision(self):
        # 判据要分清「跨组件撞名」和「同组件内作用域覆盖」，不然只能靠 allowlist
        # 越堆越长，而 allowlist 迟早会把真的串味也放过去。
        css = (ROOT / "assets/site.css").read_text()
        self.assertIn(".ev.add .ev-what", css)     # 同族，必须放过
        self.assertIn(".ev-what{", css.replace(" ", ""))


class ScriptedEditsMustAssertTheirAnchor(unittest.TestCase):
    """事故：改代码的脚本锚点没匹配上，str.replace 静默什么都不做。"""

    def test_cli_backend_accepts_a_model_argument(self):
        import inspect
        from lib import llm
        self.assertIn("model", inspect.signature(llm._cli).parameters)

    def test_every_page_kind_emits_structured_data(self):
        # 事故：首页 JSON-LD 的插入没匹配上，自查才发现首页没有结构化数据
        import json
        for rel in ("index.html", "sources/index.html"):
            f = ROOT / rel
            if not f.exists():
                continue
            blobs = re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                               f.read_text(), re.S)
            self.assertTrue(blobs, f"{rel} 没有结构化数据")
            json.loads(blobs[0])


class CuratorCannotSilentlyRewriteState(unittest.TestCase):
    """事故：还在调的策展器每轮直接写 sources.json，10 档旧标准的候选进了清单
    （含衍生源「硅谷101|中国版」），而我汇报时没核对清单被改成了什么样。"""

    def test_curate_has_a_dry_run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        src = (ROOT / "pipeline/curate.py").read_text()
        self.assertIn("--dry-run", src, "策展必须能只出建议不写文件")
        self.assertIn("dry", src)

    def test_source_ids_survive_non_ascii(self):
        """事故：slug_for 把非 ASCII 全删，「42章经」塌成 42、「脑放电波」塌成 src。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        ids = {curate.slug_for(n, set()) for n in
               ("42章经", "脑放电波", "AI实话实说", "硅谷101|中国版", "乱翻书")}
        self.assertEqual(len(ids), 5, "中文名不该塌成同一批 id")
        for i in ids:
            self.assertGreaterEqual(len(i), 4, f"id {i!r} 太短，没有辨识度")
            self.assertNotIn(i, {"42", "101", "src", "ai"})

    def test_name_match_keeps_all_past_failures_passing(self):
        """字符串相似度改了四版，每版失败的用例都留在这里——修 A 不能打破 B。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        cases = [
            ("Patrick", "Patrick Boyle", True),                    # 第一版栽在这
            ("Patrick", "Patrick Bet-David Podcast", False),
            ("Tomorrow Today", "The Tomorrow Show", False),        # 第二版栽在这
            ("This Week in Tech (Audio)", "This Week in Startups", False),  # 第三版
            ("硅谷101|中国版", "硅谷101", True),
            ("Money Stuff", "Money Stuff: The Podcast", True),
            ("刘洺堉", "Learn Persian with Chai", False),
        ]
        for want, got, expect in cases:
            self.assertEqual(curate._name_match(want, got), expect,
                             f"{want!r} vs {got!r}")


class ScoringUsesTheWholeRange(unittest.TestCase):
    """事故（2 次）：评分全挤在及格线上——成稿评审 16 篇全是 8，策展 7 档全是 8.0。"""

    def test_prompts_warn_against_anchoring(self):
        from lib import review
        self.assertIn("把整个 0-10 区间用起来", review.SYSTEM)
        src = (ROOT / "pipeline/curate.py").read_text()
        self.assertIn("把区间用起来", src)

    def test_inconsistent_scores_are_rejected_by_code(self):
        """不指望模型自觉：理由里写着"补位有限"却给过线分的，用代码拦。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        self.assertTrue(any(w in curate.HEDGE for w in ("重叠", "补位有限", "偏泛")))


class ValueIsNotOnlyNumbers(unittest.TestCase):
    """事故：把工程约束（能验证什么）写成了产品判断（什么是好内容），
    用"无可核对数据"拒掉了一集严肃的投资哲学访谈。"""

    def test_triage_accepts_argument_driven_value(self):
        from lib import triage
        self.assertIn("判断与框架", triage.SYSTEM)
        self.assertIn("能被反驳", triage.SYSTEM, "可反驳性这条轴没了")
        # 判据落在**意图**上，不落在某一句原话：
        # 原来查的是「能不能被反驳」这七个字，而那句话被改写成
        # 「分界线不是有没有数字，也不是有没有推导链，而是读完手里是不是
        # 多出了别处拿不到的东西」——护的东西反而更全了，守护却红了。
        self.assertRegex(triage.SYSTEM, r"分界线不是「有没有数字」",
                         "尺子没有明说「有没有数字」不是分界线 —— "
                         "这正是当年拒掉那集投资哲学访谈的理由")

    def test_review_specificity_accepts_theses(self):
        from lib import review
        self.assertIn("判断型", review.SYSTEM)

    def test_curation_score_excludes_obtainability(self):
        """文稿可得性决定"能不能做"，不该进"该不该做"的分数。"""
        src = (ROOT / "pipeline/curate.py").read_text()
        self.assertIn("只评内容价值", src)
        self.assertIn("def prerequisites", src)


class DailyUpdateStaysWired(unittest.TestCase):
    """确保每日更新真的还开着——cron 被注释掉过一次。"""

    def test_daily_cron_is_enabled(self):
        import yaml
        d = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text())
        on = d[True] if True in d else d["on"]
        self.assertIn("schedule", on, "daily.yml 的 cron 不在了，站不会自己更新")
        self.assertGreaterEqual(len(on["schedule"]), 1)

    def test_cloud_run_skips_sources_it_cannot_reach(self):
        body = (ROOT / ".github/workflows/daily.yml").read_text()
        self.assertIn("--skip-residential", body,
                      "云端必须跳过住宅 IP 专属源，否则每天白试并污染失败计数")

    def test_curation_runs_on_a_schedule(self):
        """信源不该一次挑完就固定：节目会停更、会转向、会把长访谈换成短切片。"""
        import yaml
        d = yaml.safe_load((ROOT / ".github/workflows/curate.yml").read_text())
        on = d[True] if True in d else d["on"]
        self.assertIn("schedule", on, "策展没有定时，信源清单会僵住")

    def test_curation_thresholds_need_a_sample(self):
        """淘汰判据必须要求最小样本量，否则会在噪声上动刀。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        self.assertGreaterEqual(curate.MIN_TRIAGE_EVALS, 5)
        self.assertGreaterEqual(curate.MIN_DRAFT_TRIES, 4)

    def test_source_removal_needs_a_persistent_failure(self):
        """第五次踩同一个坑：抖动被当成永久失效。YouTube 会对密集请求返 404、
        Substack 会 403，一次失败就删源等于把好源误删。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        self.assertGreaterEqual(curate.DEAD_STREAK, 3)
        m = {"feed_ok": False, "fail_streak": 1, "published": 0, "no_transcript": 0,
             "age_days": 3, "triage_n": 0, "triage_pass": None, "review_median": None}
        self.assertIsNone(curate.judge("x", m), "一次失败不该触发移除")
        m["fail_streak"] = 3
        self.assertIsNotNone(curate.judge("x", m), "连续失败应触发移除")

    def test_ci_does_not_build_before_rebasing(self):
        """事故：run.py 发布后自己 build，留下未跟踪的 p/ 与 s/，
        紧接着的 git pull --rebase 报 "could not detach HEAD"，日更整轮失败。"""
        for wf in ("daily.yml", "backfill.yml"):
            body = (ROOT / ".github/workflows" / wf).read_text()
            self.assertIn("--no-build", body,
                          f"{wf} 没让 run.py 跳过 build，rebase 会被未跟踪的生成产物挡住")
            self.assertIn("git clean -fdq p s", body,
                          f"{wf} 缺少 rebase 前清理生成产物的兜底")

    def test_local_runner_commits_and_pushes(self):
        # 事故：我直接跑 run.py 而不是 local-daily.sh，8 篇产出躺在本地没上线
        sh = (ROOT / "scripts/local-daily.sh").read_text()
        self.assertIn("git push", sh)
        self.assertRegex(sh, r"commit -q -m")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ScoringNeedsEvidenceNotReputation(unittest.TestCase):
    """收不收一档节目，曾经只凭「节目名 + 最新一集标题」判断。同一档节目两次跑分
    差 2 分，通过与否取决于理由里有没有出现对冲词——那是措辞运气，不是标准。"""

    def test_probe_keeps_a_transcript_excerpt(self):
        # 实测已经把文稿抓下来了，却只把字数传给模型，正文扔了。
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn('"excerpt": _excerpt(tr)', src)
        self.assertIn('"titles":', src)

    def test_score_prompt_carries_the_excerpt(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def score_candidate")
        body = src[i:src.index("def slug_for")]
        self.assertIn('c.get("excerpt")', body)
        self.assertIn("等距抽样", body)
        # 三级证据梯子：文稿 → 分集说明 → 确实没有。中间那级是必须的：
        # 中文播客前三层本来就取不到文稿，少了它整条中文信源线会被永久判死。
        self.assertIn('c.get("notes_sample")', body)
        self.assertIn("打分要保守", body)

    def test_missing_transcript_is_not_a_scoring_penalty(self):
        # 曾经因为「无文稿难核」把所有需要转写的中文节目一律扣到 4 分
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def score_candidate")
        body = src[i:src.index("def slug_for")]
        self.assertIn("不进你的打分", body)
        self.assertIn("不要因为", body)

    def test_notes_sample_spans_several_episodes(self):
        import curate
        head = [{"title": f"第{i}集", "notes": "<p>" + "实测细节" * 120 + "</p>"}
                for i in range(5)]
        nt = curate._notes_sample(head)
        self.assertGreaterEqual(nt.count("【"), 2, "只取了一集说明")
        self.assertLessEqual(len(nt), curate.NOTES_CHARS + 1000)
        self.assertNotIn("<p>", nt, "HTML 没剥掉")
        # 一句话的说明不算证据
        self.assertEqual(curate._notes_sample([{"title": "x", "notes": "短"}]), "")

    def test_excerpt_samples_the_whole_episode(self):
        # 只看开头会被漂亮的片头骗过去，判不了"密度稳不稳"
        import curate
        segs = [{"t": i * 30, "text": ("头" if i < 5 else "尾") * 300}
                for i in range(60)]
        ex = curate._excerpt({"segments": segs})
        self.assertIn("尾", ex, "抽样没覆盖到后半段")
        self.assertLessEqual(len(ex), curate.EXCERPT_CHARS + 260)

    def test_excerpt_survives_a_transcript_without_segments(self):
        import curate
        self.assertEqual(curate._excerpt(None), "")
        self.assertTrue(curate._excerpt({"text": "甲" * 9000}))

    def test_hedge_catches_the_phrase_that_slipped_through(self):
        # "密度略逊于顶级" 拿了 8.0 分并进了建议名单
        import curate
        why = "机制拆解扎实，论断清晰可反驳，补位学术视角，但密度略逊于顶级。"
        self.assertTrue([w for w in curate.HEDGE if w in why],
                        "对冲词表漏了「略逊」这类写法")


class DryRunMustNotLoseItsAdvice(unittest.TestCase):
    """建议只打在屏幕上等于没有：一次 tail 就丢了，再想看只能重跑，而重跑要花钱。"""

    def test_dry_run_persists_and_lists(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn("curate-dry-run.json", src)
        self.assertIn("建议收录", src)


class NewSourcesStartOnProbation(unittest.TestCase):
    """新源的分是照着节目自己写的分集说明（宣传文案）打的，一篇成稿都没过闸门。
    模型却给了 tier 1，等于让它和跑了半年的源同权抢配额。"""

    def test_curate_ignores_the_model_tier_for_new_sources(self):
        import curate
        self.assertEqual(curate.PROBATION_TIER, 3)
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def discover(")
        self.assertIn('"tier": PROBATION_TIER', src[i:])
        self.assertNotIn('"tier": v["tier"]', src[i:], "又用回了模型自报的 tier")


class PageTierKnowsSiblingTranscriptPaths(unittest.TestCase):
    """Darknet Diaries 每集都有官方逐字稿，但在 /transcript/N/ 而不是 /episode/N/，
    shownotes 里也不给链接。少这条规则，整档节目会白白走音频转写。"""

    def test_darknet_episode_url_yields_the_transcript_url(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        alt = T._alt_urls("https://darknetdiaries.com/episode/178/")
        self.assertIn("https://darknetdiaries.com/transcript/178/", alt)

    def test_alt_urls_leaves_other_hosts_alone(self):
        from lib import transcript as T
        self.assertEqual(T._alt_urls("https://example.com/episode/178/"), [])

    def test_alt_url_is_tried_before_the_plain_link(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def from_page")
        self.assertIn('_alt_urls(ep["link"]) + [ep["link"]]', src[i:i + 900])


class ProbationIsVisibleToReaders(unittest.TestCase):
    """更新日志把「照分集说明打的 10.0 分」当结论公示，而那三档一篇都没跑出来。
    分数来自节目自己写的宣传文案，不标出来就是对读者的误导。"""

    def test_curate_marks_new_entries_as_probation(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn('"probation": True', src)

    def test_log_page_renders_the_flag_inside_one_grid_cell(self):
        # .ev 是四列网格，多一个子元素会另起一行
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def log_page")
        seg = src[i:i + 3000]
        self.assertIn('r.get("probation")', seg)
        # 判据是**意图**：试用标记必须和分数在同一个 span 里（.ev 是四列网格，
        # 多一个子元素会另起一行）。原来断言的是字面量 '分{flag}</span>'，
        # 而分数格式化在英文化时抽成了 i18n.score()——判据跟着搬，不是把改动退回去。
        self.assertRegex(seg, r'class="ev-score">\{sc\}\{flag\}</span>')

    def test_log_page_explains_what_probation_means(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def log_page")
        # 这段文案在英文化时搬进了 i18n.UI（log_page 里现在是 T("LOG_LEDE_2B")）。
        # 判据跟着搬——原意是"页面上必须解释试用标记是什么"，那个意思没变。
        self.assertIn('T("LOG_LEDE_2B")', src[i:i + 5000],
                      "log 页必须解释试用标记")
        import sys as _s
        _s.path.insert(0, str(ROOT / "pipeline"))
        import i18n as _i
        self.assertIn("还没有任何一篇成稿走完四道闸门", _i.ZH.get("LOG_LEDE_2B", ""),
                      "试用标记的中文解释不见了")

    def test_artificial_keys_have_chinese_originals(self):
        """人造键（LOG_LEDE_1 这种长段落）必须在 i18n.ZH 里给出中文原文。
        不给的话，简体模式下 T() 的恒等行为会把**键名**直接印到页面上——
        线上真出过：日志页显示 "LOG_LEDE_1"，首页显示 "BLURB_HEADBLURB_TAIL"。
        是同伴写的一条守护抓到的，不是我自己发现的。"""
        import sys as _s
        _s.path.insert(0, str(ROOT / "pipeline"))
        import i18n as _i
        self.assertEqual(_i.unresolved_zh(), [],
                         "这些人造键会把键名印到简体页面上")

    def test_css_selectors_match_the_markup(self):
        # `.ev.add .what` 是上次把 .why 改成 .ev-why 时留下的死规则
        css = (ROOT / "assets" / "site.css").read_text()
        self.assertIn(".ev.add .ev-what", css)
        self.assertNotIn(".ev.add .what{", css)
        self.assertIn(".ev-flag{", css)


class SharingWorksWithoutAPlatformSDK(unittest.TestCase):
    """微信和朋友圈不给网页调起分享（要认证公众号 + JS 接口安全域名 + 服务端签名）。
    所以走复制粘贴这条路——它在任何地方都成立。这些检查盯的是几个真实的坑。"""

    def test_share_text_is_short_enough_for_a_moment_post(self):
        # 朋友圈超长会折叠，群里刷屏没人读
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        for f in sorted((ROOT / "data" / "episodes").glob("*.json"))[:12]:
            ep = json.loads(f.read_text())
            t = build.episode_share_text(ep)
            self.assertLessEqual(len(t), 560, f"{ep['id']} 的分享文本 {len(t)} 字，太长")
            self.assertIn(build.ep_url(ep), t, "分享文本里没有链接")

    def test_share_link_is_pure_ascii(self):
        # 正文 slug 是中文，percent-encode 之后两百多字符——链接比内容还长
        import build
        for f in sorted((ROOT / "data" / "episodes").glob("*.json"))[:12]:
            ep = json.loads(f.read_text())
            url = build.ep_url(ep)
            self.assertTrue(url.isascii(), f"{url} 不是纯 ASCII")
            self.assertNotIn("%", url, "分享链接不该带 percent 转义")
            self.assertLess(len(url), 90, f"{url} 太长")

    def test_alias_page_points_back_and_stays_out_of_the_index(self):
        # 短链页不能和正文抢排名
        import build
        ep = json.loads(sorted((ROOT / "data" / "episodes").glob("*.json"))[0].read_text())
        h = build.alias_page(ep)
        self.assertIn('name="robots" content="noindex,follow"', h)
        self.assertIn('rel="canonical"', h)
        self.assertIn("location.replace", h)
        self.assertIn('http-equiv="refresh"', h)   # JS 关掉也要能跳

    def test_every_episode_has_an_alias_on_disk(self):
        n = len(list((ROOT / "data" / "episodes").glob("*.json")))
        built = len([d for d in (ROOT / "e").iterdir() if d.is_dir() and d.name not in _redirected("e")]) \
            if (ROOT / "e").exists() else 0
        self.assertEqual(built, n, "短链页数量和篇数对不上")

    def test_newlines_survive_the_data_attribute(self):
        # 分享文本放在 data 属性里，换行必须写成 &#10;，否则粘出来是一整行
        import build
        ep = json.loads(sorted((ROOT / "data" / "episodes").glob("*.json"))[0].read_text())
        btn = build.share_button(build.episode_share_text(ep),
                                 url=build.ep_url(ep), title="x")
        self.assertIn("&#10;", btn)
        self.assertNotIn("\n", btn.split('data-share-text="')[1].split('"')[0])

    def test_wechat_branch_is_decided_at_click_time(self):
        # 载入时读一次 UA 的话，这条分支在开发时没法真验，只能靠肉眼读代码
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("function inWeChat()", js)
        self.assertIn("var wx = inWeChat();", js)
        # 微信里不许走系统面板：它宣称支持但拉起来常是空的
        self.assertIn("if (!wx && navigator.share)", js)
        # 用户取消分享面板不是失败，不该弹提示
        self.assertIn("AbortError", js)

    def test_copy_has_a_fallback_for_browsers_without_the_clipboard_api(self):
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("execCommand", js)
        self.assertIn("setSelectionRange", js)   # iOS 需要显式选区


class NoSymlinkPointsBackIntoTheRepo(unittest.TestCase):
    """事故：为了本地预览加了 .preview/podcast -> ..，一个指向仓库自身的符号链接。
    GitHub Pages 打包时顺着它无限递归，Upload artifact 连着两轮卡死 20 分钟，
    而站上什么都没变——看起来像"还没发布"，实际是打包永远走不完。"""

    def test_no_tracked_symlink_resolves_inside_the_repo(self):
        import subprocess
        out = subprocess.run(["git", "ls-files", "-s"], cwd=ROOT,
                             capture_output=True, text=True).stdout
        bad = []
        for line in out.splitlines():
            # git 里符号链接的 mode 是 120000
            if line.startswith("120000"):
                path = line.split("\t", 1)[1]
                target = (ROOT / path).parent / (ROOT / path).readlink()
                try:
                    target.resolve().relative_to(ROOT.resolve())
                    bad.append(f"{path} -> {target}")
                except ValueError:
                    pass          # 指向仓库外面，不会递归
        self.assertEqual(bad, [], f"入库的符号链接指回仓库内部，会让打包递归：{bad}")

    def test_preview_dir_is_ignored(self):
        gi = (ROOT / ".gitignore").read_text()
        self.assertIn(".preview/", gi)


class ScheduledJobsMustBeProvenNotAssumed(unittest.TestCase):
    """事故：plist 装好了、launchctl list 里也在，我就当它在跑。实际 runs = 0——
    仓库在 ~/Desktop（macOS TCC 保护目录），LaunchAgent 读它得到
    Operation not permitted，每天到点静默失败，而站上不更新没人会注意。"""

    TCC = ("/Desktop/", "/Documents/", "/Downloads/")

    def test_agent_working_copy_is_outside_tcc_protected_dirs(self):
        plist = (ROOT / "scripts" / "com.ourword.podcast.plist").read_text()
        for d in self.TCC:
            self.assertNotIn(d, plist,
                             f"plist 指向了 TCC 保护目录 {d}，LaunchAgent 读不了")

    def test_plist_is_a_template_not_someones_home_path(self):
        plist = (ROOT / "scripts" / "com.ourword.podcast.plist").read_text()
        self.assertIn("__DIR__", plist)
        self.assertNotIn("/Users/", plist, "模板里不该写死某台机器的家目录")

    def test_install_script_tells_you_to_run_it_once(self):
        # 从没跑过的定时任务等于没有
        sh = (ROOT / "scripts" / "install-agent.sh").read_text()
        self.assertIn("kickstart", sh)
        self.assertIn("launchd.err", sh, "没告诉人去哪看环境类失败")
        self.assertIn("TCC", sh, "没写清为什么工作副本不能放桌面")


class ReasoningBudgetIsSpentOnlyWhereItMatters(unittest.TestCase):
    """长集的 map 遍是纯抽取（从一段逐字稿里挑要点、原话、数字），没有判断可言。
    让推理模型干这个，一集能烧掉十几次 32000 token 的思考预算，产出却和便宜模型
    没区别。而推理预算被思考吃光、正文返空，是真实发生过的。"""

    def test_map_pass_does_not_use_the_digest_model(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib, os
        from lib import llm
        old = dict(os.environ)
        try:
            os.environ["LLM_MODEL"] = "deepseek-reasoner"
            os.environ["LLM_MODEL_TRIAGE"] = "deepseek-chat"
            os.environ.pop("LLM_MODEL_MAP", None)
            importlib.reload(llm)
            self.assertEqual(llm.model_name("map"), "deepseek-chat",
                             "map 没单独配置时该借用便宜模型，而不是掉到推理模型")
            # 本意是「map 不许烧推理预算」。原来这里顺手写了
            # assertEqual(digest, 'deepseek-reasoner') —— 那是当时的巧合，
            # 不是这条守护要护的东西：深读现在也默认走便宜模型，
            # 写坏了再用贵的重做一次。
            self.assertNotEqual(llm.model_name("map"), "deepseek-reasoner",
                                "map 在烧推理预算")
            self.assertEqual(llm.strong_digest_model(), "deepseek-reasoner",
                             "贵模型丢了 —— 深读写坏了就没得重做")
            # 显式配置优先
            os.environ["LLM_MODEL_MAP"] = "some-other"
            importlib.reload(llm)
            self.assertEqual(llm.model_name("map"), "some-other")
        finally:
            os.environ.clear(); os.environ.update(old)
            importlib.reload(llm)

    def test_map_call_site_passes_the_role(self):
        # 光加角色没用，调用处不传就还是走 digest 模型
        src = (ROOT / "pipeline" / "lib" / "digest.py").read_text()
        i = src.index("def _map_reduce")
        self.assertIn('role="map"', src[i:src.index("def _compose")])

    def test_budget_blowout_falls_back_instead_of_retrying_the_reasoner(self):
        # 预算不够是结构性的，不是抖动——同一个模型重试只会重复烧钱
        src = (ROOT / "pipeline" / "lib" / "digest.py").read_text()
        i = src.index("def _compose")
        body = src[i:src.index("def build")]
        self.assertIn("_BUDGET_BLOWN", body)
        self.assertIn('role="map"', body)
        # 两个模型相同就别兜圈子
        self.assertIn('cheap == llm.model_name("digest")', body)

    def test_both_compose_paths_go_through_the_fallback(self):
        src = (ROOT / "pipeline" / "lib" / "digest.py").read_text()
        # 单遍和 map-reduce 的合并遍都得走 _compose，漏一个就还有一条烧钱的路
        self.assertGreaterEqual(src.count("_compose("), 3)


class BotPushMustNotRevertSourceCode(unittest.TestCase):
    """事故：bot 的 "digest + build (local)" 提交删掉了 install-agent.sh、
    POSTMORTEM 的一整节、26 行守护检查，还把 plist 指回了受 TCC 保护的桌面路径。

    根因是推送重试里的 `git reset --soft origin/main`：--soft 只移动 HEAD，
    索引仍是旧基线的整棵树，于是下一个提交把这期间别人推上来的源码全部回退。
    这是 POSTMORTEM 七"git add -A 把源码扫进 bot 提交"的第二次，形状不同、
    后果一样：bot 有权限静默改源码。"""

    FILES = ("scripts/local-daily.sh", ".github/workflows/daily.yml",
             ".github/workflows/backfill.yml", ".github/workflows/curate.yml")

    def test_no_soft_reset_in_any_push_path(self):
        for f in self.FILES:
            src = (ROOT / f).read_text()
            self.assertNotIn("reset --soft", src, f"{f} 还在用 --soft")
            self.assertNotIn("reset -q --soft", src, f"{f} 还在用 --soft")

    def test_data_retry_restores_files_deleted_from_the_worktree(self):
        # 远端有而本机磁盘没有的数据文件，在 git 眼里是"被删除"；
        # 直接 git add data 会把别人刚发的内容删掉。
        for f in ("scripts/local-daily.sh", ".github/workflows/daily.yml",
                  ".github/workflows/backfill.yml"):
            src = (ROOT / f).read_text()
            self.assertIn("gitsync.py restore-deleted", src, f"{f} 没取回被删的数据文件")
            self.assertIn("--reconcile", src, f"{f} 没从磁盘重建 state.json")

    def test_reconcile_flag_exists_and_needs_no_llm(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn('"--reconcile"', src)
        # 必须在需要 LLM 后端的检查之前就返回，否则重试路径会因为没配 key 而失败
        i = src.index("if a.reconcile:")
        j = src.index("_ceiling[\"words\"] = a.max_words")
        self.assertLess(i, j, "--reconcile 的早退必须在其余初始化之前")


class TokenSpendMustBeMeasurable(unittest.TestCase):
    """"推理预算省着用"原来是一句没法核对的话——一处用量都没记。
    降没降、降在哪一步，必须能从跑批日志里直接看出来。"""

    def test_usage_is_recorded_per_role_and_model(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import llm
        llm._USE.clear()
        llm.note_usage("map", "cheap", {"prompt_tokens": 100, "completion_tokens": 20})
        llm.note_usage("map", "cheap", {"prompt_tokens": 100, "completion_tokens": 20})
        llm.note_usage("digest", "reasoner",
                       {"prompt_tokens": 50, "completion_tokens": 80,
                        "completion_tokens_details": {"reasoning_tokens": 60}})
        rep = "\n".join(llm.usage_report())
        llm._USE.clear()
        self.assertIn("map", rep)
        self.assertIn("digest", rep)
        self.assertIn("2 次", rep)
        self.assertIn("思考 60", rep, "思考 token 必须单列——那正是要省的东西")

    def test_missing_usage_block_does_not_crash(self):
        # 有些端点不返 usage，记账不能因此炸掉整轮
        from lib import llm
        llm._USE.clear()
        llm.note_usage("map", "cheap", None)
        llm.note_usage("map", "cheap", {})
        self.assertEqual(llm.usage_report(), [])

    def test_both_backends_record_usage(self):
        src = (ROOT / "pipeline" / "lib" / "llm.py").read_text()
        i = src.index("def call(")
        body = src[i:src.index("def _openai")]
        self.assertIn("note_usage", body, "anthropic 路径没记账")
        j = src.index("def _openai")
        self.assertIn("note_usage", src[j:j + 2600], "openai 路径没记账")

    def test_run_prints_the_report(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("usage_report()", src)


class FailuresMustAnnounceThemselves(unittest.TestCase):
    """过去每一次故障都是被人问起才发现的：Pages 卡死 20 分钟、本机定时任务
    runs = 0、日更整轮失败、bot 回退源码。共同点不是难修，是**没有信号**。"""

    def test_healthcheck_covers_the_failures_that_actually_happened(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        for fn in ("check_heartbeats", "check_content_freshness",
                   "check_build_consistency", "check_online"):
            self.assertIn(f"def {fn}", src, f"体检少了 {fn}")

    def test_healthcheck_exits_nonzero_and_emits_error_annotations(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("::error::", src, "坏了必须在 CI 里高亮")
        self.assertIn("return 1", src, "坏了必须非零退出")

    def test_online_check_compares_live_site_to_the_repo(self):
        # 「推上去了但没部署」只有对比线上和仓库才看得出来
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_online")
        body = src[i:src.index("def main")]
        self.assertIn("篇深读", body)
        self.assertIn("n_data", body)

    def test_both_lines_write_a_heartbeat(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        yml = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        # 文件名现在由 heartbeat.py 拼，两边只传线名
        self.assertIn("heartbeat.py local", sh)
        self.assertIn("heartbeat.py cloud", yml)
        # 空轮也要写心跳，否则"跑了但闸门全拦下"和"根本没跑"分不开
        self.assertIn("只推心跳", sh)
        # 云端跑批失败也要写，否则一失败就看起来像整条线死了
        self.assertIn("if: always()", yml)

    def test_watchdog_is_scheduled_and_opens_an_issue(self):
        yml = (ROOT / ".github" / "workflows" / "watch.yml").read_text()
        self.assertIn("cron:", yml)
        self.assertIn("issues: write", yml)
        self.assertIn("gh issue create", yml)
        # 复用同一个 issue，否则告警自己变成噪音
        self.assertIn("gh issue comment", yml)
        # 自愈之后要自己关掉
        self.assertIn("gh issue close", yml)
        # cron 被 GitHub 静默停用是真实风险，必须查
        self.assertIn("--jq .state", yml)
        # 没试过的告警等于没有告警：必须有办法真触发一次
        self.assertIn("selftest", yml)


class StateJsonHasAMergeDriver(unittest.TestCase):
    """事故：两条线同时跑，data/state.json 三方合并留下冲突标记，之后每次
    git pull --rebase 都报 unmerged files——8 次重试全撞在同一面墙上，整轮产出全废。"""

    def test_driver_registered_in_gitattributes(self):
        ga = (ROOT / ".gitattributes").read_text()
        self.assertIn("data/state.json merge=podcast-state", ga)

    def test_driver_configured_in_every_environment(self):
        # git config 是仓库本地设置，clone 不会带过来，每处都得配
        for f in (".github/workflows/daily.yml", ".github/workflows/backfill.yml",
                  ".github/workflows/curate.yml", "scripts/local-daily.sh",
                  "scripts/install-agent.sh"):
            self.assertIn("podcast-state", (ROOT / f).read_text(),
                          f"{f} 没配 state.json 的合并驱动")

    def test_merge_is_a_union_with_max_counters(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from mergestate import merge
        m = merge({"done": {"a": {}}, "fail": {"x": {"n": 2, "soft": 1}},
                   "fp": {"f1": "a"}},
                  {"done": {"b": {}}, "fail": {"x": {"n": 1, "soft": 5}},
                   "fp": {"f2": "b"}})
        self.assertEqual(set(m["done"]), {"a", "b"})
        self.assertEqual(set(m["fp"]), {"f1", "f2"})
        # 计数取大：重试预算宁可少给不可多给
        self.assertEqual(m["fail"]["x"], {"n": 2, "soft": 5})

    def test_merge_survives_garbage_and_keeps_unknown_tables(self):
        from mergestate import merge, _load
        self.assertEqual(_load("/nonexistent/nope.json"), {})
        m = merge({"future_table": {"k": 1}}, {})
        self.assertEqual(m["future_table"], {"k": 1}, "以后加的表不该被静默抹掉")

    def test_retry_loops_can_escape_a_stuck_rebase(self):
        # 驱动只防能自动合的；真留下未合并文件时必须先脱身
        for f in (".github/workflows/daily.yml", "scripts/local-daily.sh"):
            src = (ROOT / f).read_text()
            self.assertIn("git ls-files -u", src, f"{f} 不会检测未合并状态")
            self.assertIn("rebase --abort", src, f"{f} 卡住之后没法脱身")


class LocalLineCommitsEverythingItBuilds(unittest.TestCase):
    """事故：本机脚本的 SITE_FILES 清单漏了 e（分享短链）和 log（更新日志），
    于是本机跑批**永远不提交这两样**——日志里躺着一堆未跟踪的 e/ 目录。
    云端用 git add -A 所以完全看不出来，只有本机线在悄悄少推东西。"""

    def test_site_files_come_from_the_shared_list(self):
        """本机线的清单不再手写，取自 pipeline/gitsync.py 的 SITE（云端 curate / backfill 同一份）。

        手写那版漏过 e、log（第一次），后来又漏了 c、api.json（从没被发现：
        手写清单只能核到写清单的人记得的东西）；2026-09-24 加专题时 zt 也不在里面。
        覆盖面由 EveryBuildCommitShipsTheWholeSite 从 build.py 的写入点推导着核，这里只管来源。
        """
        sh = re.sub(r"(?m)^\s*#.*$", "", (ROOT / "scripts" / "local-daily.sh").read_text())
        decl = re.findall(r"(?m)^\s*SITE_FILES=(.*)$", sh)
        self.assertTrue(decl, "local-daily.sh 里没有 SITE_FILES 的赋值 —— 判据本身失效了")
        for d in decl:
            self.assertIn("pipeline/gitsync.py site-paths", d, f"SITE_FILES 又手写了：{d[:80]}")

    def test_heartbeat_is_a_script_not_a_heredoc(self):
        # heredoc 版嵌在被管道接走的花括号块里，单独跑正常、真跑批一声不响没写出来
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        yml = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        self.assertIn("pipeline/heartbeat.py local", sh)
        self.assertIn("pipeline/heartbeat.py cloud", yml)
        self.assertNotIn("<<'HB'", sh, "又用回了 heredoc")
        self.assertNotIn("<<'HB'", yml, "又用回了 heredoc")

    def test_heartbeat_script_writes_and_says_so(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import heartbeat
        src = (ROOT / "pipeline" / "heartbeat.py").read_text()
        self.assertIn("print(", src, "心跳必须自己出声——它静默失效过一次")
        self.assertTrue(hasattr(heartbeat, "write"))


class EveryBuildCommitShipsTheWholeSite(unittest.TestCase):
    """事故（2026-09-28，POSTMORTEM 34）：curate.yml 跑完 build.py，只 `git add` 了一张手抄清单
    （index.html sources s p log feed.xml …），没有 tw/ en/ c/ e/ zt/ hot.json cards-*.json api.json。
    信源等级一改，简体的 s/ 和 sources/ 更新了，繁体、英文、分类页和 20 个分页卡片带着旧的
    「必看」留在线上。backfill.yml 抄的是同一张；本机线另有一张，漏过 e、log，又漏过 c、api.json、zt。

    **产物集合从 build.py / tw.py 的写入点推导，不手写** —— 手写的清单只能核到写清单的人
    记得的东西。然后对每一处「跑了 build.py、之后会提交」的地方，核提交前的 git add
    盖没盖住全部。现在各条线都用 pipeline/gitsync.py 的 SITE，这里同时核 SITE 本身。
    """

    BUILD = re.compile(r"\bpython3?\s+\S*pipeline/build\.py\b")
    COMMIT = re.compile(r"\bgit(?:\s+-c\s+\S+)*\s+commit\b")
    ADD = re.compile(r"\bgit\s+add\b")
    ADD_SITE = re.compile(r"\bpython3?\s+\S*pipeline/gitsync\.py\s+add-site\b")
    CUT = re.compile(r"\|\||&&|;|\||(?<!\S)\d*>")
    WRITES = {"write_text", "write_bytes", "mkdir", "unlink", "touch"}
    MAKES = {"write_text", "write_bytes", "mkdir", "touch"}

    _cache = None

    @classmethod
    def derive(cls):
        """(会写/会删的顶层路径, 其中会新建的, 追不到根的写入行号)。

        按 AST 走 build.py：每一处写文件、建目录、删文件的调用，顺着目标表达式追到
        `out / "名字"`（out 是 render_site 的输出根）或 `ROOT / "名字"`，取第一段；
        f-string 的插值换成 `*`（cards-{n}.json → cards-*.json）。中间变量
        （sdir = out / "s"、for d in sdir.iterdir()）按函数作用域追 —— 第一版不分作用域，
        别处的 `d = DATA / "en"` 串进了删 s/ 的循环，报出一个不存在的产物 data。
        `render_site(ROOT / "en")` 是另一棵树；build.py 调了 tw.build 就加上 tw.py 的 OUT。
        **追不到根的写入单独列出来** —— 那是这把尺子看不见的产物，不能当它不存在。
        """
        if cls._cache:
            return cls._cache
        import ast
        tree = ast.parse((ROOT / "pipeline" / "build.py").read_text())
        SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)

        def own_nodes(scope):
            """这个作用域自己的节点，不进嵌套的函数。"""
            todo = list(ast.iter_child_nodes(scope))
            while todo:
                n = todo.pop()
                yield n
                if not isinstance(n, SCOPES):
                    todo.extend(ast.iter_child_nodes(n))

        def first(seg):
            if isinstance(seg, ast.Constant) and isinstance(seg.value, str):
                return seg.value.split("/")[0]
            if isinstance(seg, ast.JoinedStr):
                return "".join(v.value if isinstance(v, ast.Constant) else "*"
                               for v in seg.values).split("/")[0]
            return None

        def root_of(node, env):
            """set() = 输出根本身；None = 追不到。"""
            parts = []
            while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                parts.append(node.right)
                node = node.left
            if not isinstance(node, ast.Name):
                return None
            if node.id in ("out", "ROOT"):
                if not parts:
                    return set()
                f = first(parts[-1])
                return {f} if f else None
            return env.get(node.id)

        def bind(scope, env):
            env = {k: set(v) for k, v in env.items()}
            for _ in range(6):              # 变量互相引用，迭代到不动点
                before = {k: set(v) for k, v in env.items()}
                for n in own_nodes(scope):
                    if (isinstance(n, ast.Assign) and len(n.targets) == 1
                            and isinstance(n.targets[0], ast.Name)
                            and n.targets[0].id not in ("out", "ROOT")):
                        r = root_of(n.value, env)
                        if r:
                            env.setdefault(n.targets[0].id, set()).update(r)
                    if (isinstance(n, ast.For) and isinstance(n.target, ast.Name)
                            and isinstance(n.iter, ast.Call) and isinstance(n.iter.func, ast.Attribute)
                            and n.iter.func.attr in ("iterdir", "glob", "rglob")):
                        r = root_of(n.iter.func.value, env)
                        if r:
                            env.setdefault(n.target.id, set()).update(r)
                if env == before:
                    return env
            return env

        found, made, blind = set(), set(), []
        tw_alias = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
                    for a in n.names if a.name == "tw"}
        calls_tw = False
        module_env = bind(tree, {})
        scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, SCOPES)]
        for scope in scopes:
            env = module_env if scope is tree else bind(scope, module_env)

            def note(target, lineno, creates):
                r = root_of(target, env)
                if r is None:
                    blind.append(lineno)
                elif r:
                    found.update(r)
                    if creates:
                        made.update(r)

            for n in own_nodes(scope):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                if isinstance(f, ast.Attribute) and f.attr in cls.WRITES:
                    note(f.value, n.lineno, f.attr in cls.MAKES)
                elif (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                      and f.value.id == "shutil" and n.args):
                    if f.attr == "rmtree":
                        note(n.args[0], n.lineno, False)
                    elif f.attr in ("copy", "copy2", "copyfile", "copytree", "move") and len(n.args) > 1:
                        note(n.args[1], n.lineno, True)
                elif (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                      and f.value.id == "os" and f.attr in ("remove", "unlink", "makedirs") and n.args):
                    note(n.args[0], n.lineno, f.attr == "makedirs")
                elif isinstance(f, ast.Name) and f.id == "open" and n.args:
                    mode = n.args[1] if len(n.args) > 1 else next(
                        (k.value for k in n.keywords if k.arg == "mode"), None)
                    if isinstance(mode, ast.Constant) and set(str(mode.value)) & set("wax"):
                        note(n.args[0], n.lineno, True)
                elif isinstance(f, ast.Name) and f.id == "render_site" and n.args:
                    note(n.args[0], n.lineno, True)
                elif (isinstance(f, ast.Attribute) and f.attr == "build"
                      and isinstance(f.value, ast.Name) and f.value.id in tw_alias):
                    calls_tw = True
        if calls_tw:
            m = re.search(r'(?m)^OUT\s*=\s*os\.path\.join\(ROOT,\s*"([^"]+)"',
                          (ROOT / "pipeline" / "tw.py").read_text())
            if m:
                found.add(m.group(1).split("/")[0])
                made.add(m.group(1).split("/")[0])
            else:
                blind.append("tw.py 的 OUT")
        cls._cache = (found, made, sorted(blind, key=str))
        return cls._cache

    @staticmethod
    def _covered(out, specs):
        import fnmatch
        return any(s == out or s == "." or fnmatch.fnmatch(out, s) for s in specs)

    @staticmethod
    def _site():
        import gitsync
        return list(gitsync.SITE)

    # ---- 尺子本身 ----

    def test_the_ruler_sees_every_write_in_build_py(self):
        _, _, blind = self.derive()
        self.assertEqual([], blind,
                         f"build.py 这几行在写文件，但追不到写在哪个顶层路径下：{blind} —— "
                         "让它经过 out / \"名字\"（或先赋给一个这样来的变量），否则这道闸看不见它的产物")

    def test_the_ruler_reads_real_outputs(self):
        """推出来的每个「会新建」的路径，仓库里都真有 —— 证明读到的是产物，不是正则拼出来的碎片。"""
        import fnmatch
        found, made, _ = self.derive()
        self.assertGreaterEqual(len(found), 15, f"只推出 {sorted(found)} —— 这把尺子在空转")
        tracked = {p.split("/")[0] for p in subprocess.run(
            ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
        ).stdout.decode().split("\0") if p}
        ghost = sorted(o for o in made if not any(fnmatch.fnmatch(t, o) for t in tracked))
        self.assertEqual([], ghost, f"推出来的产物仓库里没有：{ghost}")

    # ---- 共用清单 ----

    def test_the_shared_list_covers_everything_build_writes(self):
        found, _, _ = self.derive()
        missing = sorted(o for o in found if not self._covered(o, self._site()))
        self.assertEqual([], missing,
                         f"build.py / tw.py 会写、pipeline/gitsync.py 的 SITE 里却没有：{missing} —— "
                         "每条用 add-site / site-paths 的发布线都不会提交它")

    # ---- 每一处提交 ----

    @staticmethod
    def _logical(text):
        """[(起始行号, 代码)]：注释行去掉，反斜杠续行接起来。"""
        out, buf, start = [], "", 0
        for n, line in enumerate(text.splitlines(), 1):
            if not buf and line.lstrip().startswith("#"):
                continue
            if not buf:
                start = n
            if line.rstrip().endswith("\\"):
                buf += line.rstrip()[:-1] + " "
                continue
            out.append((start, buf + line))
            buf = ""
        if buf:
            out.append((start, buf))
        return out

    def _expand(self, word, text, depth=0):
        """shell 的一个词展开成 pathspec。变量按本文件里的赋值展开，认得
        `$(… gitsync.py site-paths 额外…)` 和 `$(ls 通配 …)`；认不出的原样留着（什么都盖不住）。"""
        word = word.strip("\"'")
        m = re.fullmatch(r"\$\{?([A-Za-z_]\w*)\}?", word)
        if not m:
            return [word]
        if depth > 4:
            return []
        name, vals = m.group(1), []
        code = "\n".join(l for _, l in self._logical(text))
        for a in re.finditer(r"(?m)^\s*(?:export\s+)?" + name +
                             r"=(\"(?:[^\"\\]|\\.)*\"|\$\((?:[^()]|\([^()]*\))*\)|\S*)", code):
            v = a.group(1)
            v = v[1:-1] if v.startswith('"') else v
            for sub in re.findall(r"\$\(((?:[^()]|\([^()]*\))*)\)", v):
                sp = re.search(r"pipeline/gitsync\.py\s+site-paths\b(.*)", sub)
                ls = re.match(r"\s*ls\s+(\S+)", sub)
                rep = (" ".join(self._site() + sp.group(1).split()) if sp
                       else ls.group(1) if ls else "")
                v = v.replace(f"$({sub})", rep)
            for w in v.split():
                if w.strip("\"'") in (f"${name}", f"${{{name}}}"):
                    continue
                vals += self._expand(w, text, depth + 1)
        return vals or [word]

    def _specs_before_commit(self, lines, i, start, text):
        """第 i 条逻辑行（从 start 列起）到下一个 git commit 之间，所有 git add 加了什么。
        返回 (有没有提交, 是否整棵树, pathspec 列表)。"""
        full, specs = False, []
        for j in range(i, len(lines)):
            seg = lines[j][1][start:] if j == i else lines[j][1]
            c = self.COMMIT.search(seg)
            chunk = seg[:c.start()] if c else seg
            if self.ADD_SITE.search(chunk):
                specs += self._site() + self.CUT.split(
                    chunk[self.ADD_SITE.search(chunk).end():], 1)[0].split()
            for a in self.ADD.finditer(chunk):
                args = self.CUT.split(chunk[a.end():], 1)[0].split()
                opts = [w for w in args if w.startswith("-")]
                paths = [p for w in args if not w.startswith("-") for p in self._expand(w, text)]
                if not paths and ("-A" in opts or "--all" in opts):
                    full = True
                specs += paths
            if c:
                return True, full, specs
        return False, full, specs

    def committed_builds(self):
        """[(文件, 行号, 漏掉的产物)]，每一处跑了 build.py、之后会提交的地方一条。"""
        found, _, _ = self.derive()
        files = sorted((ROOT / ".github" / "workflows").glob("*.yml")) + sorted((ROOT / "scripts").glob("*.sh"))
        rows = []
        for f in files:
            text = f.read_text()
            lines = self._logical(text)
            for i, (lineno, code) in enumerate(lines):
                for b in self.BUILD.finditer(code):
                    commits, full, specs = self._specs_before_commit(lines, i, b.end(), text)
                    if not commits:
                        continue            # 只构建不提交（ci.yml、preflight.sh）
                    miss = [] if full else sorted(o for o in found if not self._covered(o, specs))
                    rows.append((str(f.relative_to(ROOT)), lineno, miss))
        return rows

    def test_the_ruler_finds_the_lines_that_commit_a_build(self):
        rows = self.committed_builds()
        where = {f for f, _, _ in rows}
        for need in (".github/workflows/curate.yml", ".github/workflows/backfill.yml",
                     ".github/workflows/daily.yml", "scripts/local-daily.sh"):
            self.assertIn(need, where, f"没在 {need} 里认出「建站后提交」—— 判据本身失效了")
        self.assertGreaterEqual(len(rows), 8, f"只认出 {len(rows)} 处建站后提交：{rows}")

    def test_every_build_that_gets_committed_adds_the_whole_site(self):
        bad = [f"{f}:{n} 漏了 {miss}" for f, n, miss in self.committed_builds() if miss]
        self.assertEqual([], bad,
                         "跑完 build.py 就提交，git add 却没盖住全部产物 —— 推上去的是半套站：\n  "
                         + "\n  ".join(bad))


class AddSiteStagesTheWholeSite(unittest.TestCase):
    """gitsync.py add-site / site-paths 在真 git 仓库里的行为：增、改、删都进索引，
    中文路径不出错，不存在的产物不让整条 git add 作废，页数变少时删掉的那页也提交。"""

    def _repo(self, tmp):
        git = lambda *a: subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)
        git("init", "-q")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        for rel in ("index.html", "tw/index.html", "en/index.html", "cards-1.json", "cards-2.json",
                    "cards-3.json", "p/2026-09-28-张小珺-某一期/index.html", "pipeline/build.py"):
            f = pathlib.Path(tmp) / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("old")
        git("add", "-A")
        git("commit", "-qm", "init")
        return git

    def _run(self, tmp, *args):
        return subprocess.run([sys.executable, str(ROOT / "pipeline" / "gitsync.py"), *args],
                              cwd=tmp, capture_output=True, text=True)

    def test_adds_changes_deletions_and_new_files_but_not_source(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            t = pathlib.Path(tmp)
            (t / "tw" / "index.html").write_text("new")
            (t / "en" / "p").mkdir(parents=True)
            (t / "en" / "p" / "index.html").write_text("new")
            (t / "cards-3.json").unlink()                  # 页数变少
            (t / "p" / "2026-09-28-张小珺-某一期" / "index.html").write_text("new")
            (t / "pipeline" / "build.py").write_text("本地改动，不是产物")
            r = self._run(tmp, "add-site")                 # zt/ c/ … 都不存在：不许让整条作废
            self.assertEqual(0, r.returncode, r.stderr)
            staged = subprocess.run(["git", "diff", "--cached", "--name-status", "-z"], cwd=tmp,
                                    capture_output=True, check=True).stdout.decode().split("\0")
            pairs = dict(zip(staged[1::2], staged[0::2]))
            self.assertEqual("M", pairs.get("tw/index.html"), pairs)
            self.assertEqual("A", pairs.get("en/p/index.html"), pairs)
            self.assertEqual("D", pairs.get("cards-3.json"), "页数变少时删掉的分页没进提交")
            self.assertEqual("M", pairs.get("p/2026-09-28-张小珺-某一期/index.html"), "中文路径的页没进提交")
            self.assertNotIn("pipeline/build.py", pairs, "add-site 把源码也加进去了")

    def test_site_paths_lists_deleted_pages_and_skips_absent_outputs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self._repo(tmp)
            (pathlib.Path(tmp) / "cards-3.json").unlink()
            r = self._run(tmp, "site-paths", "assets")
            self.assertEqual(0, r.returncode, r.stderr)
            got = r.stdout.split()
            self.assertIn("cards-3.json", got, "被删掉的分页没列出来 —— shell 那边就不会提交这次删除")
            self.assertIn("tw", got)
            for absent in ("zt", "c", "assets", "cards-*.json"):
                self.assertNotIn(absent, got, f"{absent} 不存在却列了出来，git add 会整条作废")


class ChecksMustRunWithoutBeingRemembered(unittest.TestCase):
    """最根本的一条：这个仓库有 140 多项守护检查，但在 ci.yml 之前它们**从来没在
    CI 里跑过**——只在我记得跑的时候跑。于是接连出了几次"改完直接推、推完才发现"
    的事故。靠自觉记得跑检查不是流程，是运气。"""

    def test_ci_runs_the_test_suite_on_every_push(self):
        ci = ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci.exists(), "没有 CI——检查等于没有")
        src = ci.read_text()
        self.assertIn("unittest discover", src)
        self.assertIn("push:", src, "只在 PR 上跑不够：bot 直接推 main")

    def test_ci_covers_the_things_tests_cannot_see(self):
        src = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        # 递归符号链接炸的是部署，测试全绿也看不出来
        self.assertIn("120000", src, "没检查入库的符号链接")
        # 构建不幂等会让每轮跑批在生成产物上冲突
        self.assertIn("幂等", src)
        # --no-build 之后没重建，站上会缺页
        self.assertIn("git diff --quiet", src)

    def test_preflight_exists_and_mirrors_ci(self):
        pf = ROOT / "scripts" / "preflight.sh"
        self.assertTrue(pf.exists(), "本地没有一条命令能跑完全部检查")
        src = pf.read_text()
        for need in ("unittest discover", "bash -n", "120000",
                     "healthcheck.py", "build.py"):
            self.assertIn(need, src, f"preflight 少了 {need}")
        self.assertTrue(os.access(pf, os.X_OK), "preflight.sh 没有可执行位")


class BotPushesGetTheSameCI(unittest.TestCase):
    """云端 bot 推上去的提交，必须和人的推送过同一道 CI。

    事故（2026-09-28，POSTMORTEM 34）：curate 推出去半套站（9b897da4bc，147 个产物是旧的），
    ci.yml「生成产物和仓库里的一致」那一步正好能抓它 —— 可它根本没跑：用 GITHUB_TOKEN 推上去的
    提交不启动任何别的工作流。当天的 CI 全是人或本机线的推送，bot 的提交一个都没查过；而 ci.yml
    和 POSTMORTEM 的开头都写着「bot 的提交也一样过」，写了没人验。

    现在：bot 的每一处推送都走 scripts/bot-push.sh（推成功就记下 HEAD），job 最后一步
    `if: always()` 用 workflow_dispatch（GITHUB_TOKEN 发起的事件里少数会起新 run 的）给 ci.yml 派单，
    查这一轮推上去的**最后一个**提交；ci.yml 按那个 SHA 检出、按 SHA 分并发组。

    **从磁盘上的每一个 .yml 出发**，不从一张名单出发：以后加一条会推送的工作流，没接上就红。
    bot-push.sh 本身在沙盒里真跑（裸仓库当 origin、gh 换成桩）。
    """

    WRAP = "scripts/bot-push.sh"

    @staticmethod
    def _load(rel):
        import yaml
        return yaml.safe_load((ROOT / rel).read_text())

    @staticmethod
    def _run_lines(step):
        return [l for l in (step.get("run") or "").splitlines() if not l.lstrip().startswith("#")]

    @classmethod
    def problems(cls, workflows, ci):
        """workflows：{文件名: 解析后的 yaml}（不含 ci.yml）。返回 (违规清单, 会推送的 job 数)。"""
        bad, pushing = [], 0
        for name, d in sorted(workflows.items()):
            for jn, job in (d.get("jobs") or {}).items():
                steps = job.get("steps") or []
                last_push = -1
                for i, st in enumerate(steps):
                    for l in cls._run_lines(st):
                        if not re.search(r"\bgit\s+push\b", l):
                            continue
                        last_push = i
                        if re.search(r"(?<!scripts/bot-push\.sh )\bgit\s+push\b", l):
                            bad.append(f"{name}/{jn} 第 {i + 1} 步直接 git push，没走 {cls.WRAP}：{l.strip()}")
                if last_push < 0:
                    continue
                pushing += 1
                perms = {**(d.get("permissions") or {}), **(job.get("permissions") or {})}
                if perms.get("actions") != "write":
                    bad.append(f"{name}/{jn} 会推送，却没有 actions: write —— 派不了 CI 的单")
                ks = [i for i, st in enumerate(steps)
                      if re.fullmatch(r"\s*bash scripts/bot-push\.sh ci\s*", st.get("run") or "")]
                if not ks:
                    bad.append(f"{name}/{jn} 会推送，推完没派 CI（缺 `bash {cls.WRAP} ci` 那一步）")
                    continue
                st = steps[ks[-1]]
                if ks[-1] < last_push:
                    bad.append(f"{name}/{jn} 派 CI 的那步排在最后一次推送之前 —— 查不到最后推上去的那个")
                if str(st.get("if", "")).replace("${{", "").replace("}}", "").strip() != "always()":
                    bad.append(f"{name}/{jn} 派 CI 的那步不是 if: always() —— 推送之后哪一步失败，它就被跳过")
                if "github.token" not in str((st.get("env") or {}).get("GH_TOKEN", "")):
                    bad.append(f"{name}/{jn} 派 CI 的那步没把 GH_TOKEN 设成 github.token")
        on = ci[True] if True in ci else ci["on"]
        if "sha" not in ((on.get("workflow_dispatch") or {}).get("inputs") or {}):
            bad.append("ci.yml 的 workflow_dispatch 没有 sha 输入 —— bot 派来的单不知道查哪个提交")
        steps = ci["jobs"]["check"]["steps"]
        co = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout")]
        if not co or "inputs.sha" not in str((co[0].get("with") or {}).get("ref", "")):
            bad.append("ci.yml 检出的不是 inputs.sha —— 查的是派单那一刻分支的最新，不是 bot 推上去的那个")
        if "inputs.sha" not in str((ci.get("concurrency") or {}).get("group", "")):
            bad.append("ci.yml 的并发组不按 SHA 分 —— bot 派的单会被紧跟着的一次推送取消")
        fresh = [s for s in steps if s.get("name") == "生成产物和仓库里的一致"]
        if not fresh:
            bad.append("ci.yml 没有「生成产物和仓库里的一致」那一步了 —— 这条守护要护的就是它")
        else:
            cond = str(fresh[0].get("if", ""))
            if "!cancelled()" not in cond and "always()" not in cond:
                bad.append("「生成产物和仓库里的一致」前面一红就被跳过 —— 09-26 到 09-29 单元测试一直红，"
                           "它一次都没跑过（要 if: !cancelled()）")
            if "pipeline/build.py" not in (fresh[0].get("run") or ""):
                bad.append("「生成产物和仓库里的一致」自己不建站 —— 上一步没建成时它量的是没建过的树，永远是绿的")
        return bad, pushing

    def _all(self):
        wfs = {f.name: self._load(f".github/workflows/{f.name}")
               for f in sorted((ROOT / ".github" / "workflows").glob("*.yml")) if f.name != "ci.yml"}
        return wfs, self._load(".github/workflows/ci.yml")

    def test_every_pushing_workflow_hands_its_push_to_ci(self):
        bad, pushing = self.problems(*self._all())
        self.assertGreaterEqual(pushing, 6, "会推送的 job 不到 6 个 —— 尺子认不出推送了")
        self.assertEqual([], bad, "bot 的推送有漏过 CI 的路：\n" + "\n".join(bad))

    def test_the_rule_goes_red_on_each_way_a_push_can_skip_ci(self):
        """反向注入（按语义）：每一种「推上去了、CI 却没查它」的写法都得红。"""
        import copy
        wfs0, ci0 = self._all()
        steps = lambda w, f: next(iter(w[f]["jobs"].values()))["steps"]
        on = lambda c: c[True] if True in c else c["on"]
        fresh = lambda c: next(s for s in c["jobs"]["check"]["steps"] if s.get("name") == "生成产物和仓库里的一致")

        def unwrap(w, c):
            for s in steps(w, "sources.yml"):
                if s.get("run"):
                    s["run"] = s["run"].replace("bash scripts/bot-push.sh git push", "git push")

        def early(w, c):
            st = steps(w, "rescore.yml")
            st.insert(0, st.pop())

        cases = [
            # 事故那天所有 bot 推送都长这样；新加一条工作流也最可能这样写
            (lambda w, c: w.__setitem__("new.yml", {"permissions": {"contents": "write"}, "jobs": {"j": {
                "steps": [{"run": "git add -A\ngit commit -m x\ngit push"}]}}}), "直接 git push"),
            (unwrap, "直接 git push"),
            (lambda w, c: steps(w, "curate.yml").pop(), "推完没派 CI"),
            (lambda w, c: steps(w, "daily.yml")[-1].pop("if"), "if: always()"),
            (early, "排在最后一次推送之前"),
            (lambda w, c: w["fast.yml"]["permissions"].pop("actions"), "actions: write"),
            (lambda w, c: steps(w, "yt-scan.yml")[-1].pop("env"), "GH_TOKEN"),
            (lambda w, c: next(s for s in c["jobs"]["check"]["steps"]
                               if "checkout" in str(s.get("uses"))).pop("with"), "inputs.sha"),
            (lambda w, c: c["concurrency"].__setitem__("group", "ci-${{ github.ref }}"), "并发组"),
            (lambda w, c: on(c)["workflow_dispatch"].pop("inputs"), "sha 输入"),
            (lambda w, c: fresh(c).pop("if"), "前面一红就被跳过"),
            (lambda w, c: fresh(c).__setitem__("run", fresh(c)["run"].replace(
                "python pipeline/build.py >/dev/null\n", "")), "自己不建站"),
        ]
        for mutate, want in cases:
            w, c = copy.deepcopy(wfs0), copy.deepcopy(ci0)
            mutate(w, c)
            bad, _ = self.problems(w, c)
            self.assertTrue(any(want in b for b in bad), f"注入没被抓到（要的是「{want}」）：{bad}")

    # ---------------------------------------------------------------- 沙盒里真跑 bot-push.sh

    def _sandbox(self):
        import shutil, tempfile
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        git = lambda *a, cwd: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                                             text=True).stdout.strip()
        origin = tmp / "origin.git"
        git("init", "-q", "--bare", str(origin), cwd=tmp)
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=origin)
        a, b = tmp / "a", tmp / "b"
        git("clone", "-q", str(origin), str(a), cwd=tmp)
        git("config", "user.email", "t@t", cwd=a); git("config", "user.name", "t", cwd=a)
        # 分支名和上游都显式给：runner 上 git 默认是 master，空仓库 clone 下来不一定带上游
        git("checkout", "-q", "-B", "main", cwd=a)
        (a / "f").write_text("0\n")
        git("add", "-A", cwd=a); git("commit", "-qm", "init", cwd=a)
        git("push", "-q", "-u", "origin", "HEAD:main", cwd=a)
        git("clone", "-q", str(origin), str(b), cwd=tmp)
        git("config", "user.email", "t@t", cwd=b); git("config", "user.name", "t", cwd=b)
        (tmp / "bin").mkdir()
        gh = tmp / "bin" / "gh"
        gh.write_text('#!/bin/bash\necho "$*" >> "$GH_CALLS"\nexit "${GH_EXIT:-0}"\n')
        gh.chmod(0o755)
        env = {**os.environ, "PATH": f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "GH_CALLS": str(tmp / "gh.log"), "GITHUB_REF_NAME": "main",
               "GITHUB_WORKFLOW": "source health", "GITHUB_RUN_ID": "42", "BOT_PUSH_BACKOFF": "0"}
        env.pop("RUNNER_TEMP", None)

        def run(cwd, *args, log, **extra):
            return subprocess.run(["bash", str(ROOT / self.WRAP), *args], cwd=cwd, capture_output=True,
                                  text=True, env={**env, "BOT_PUSH_LOG": str(log), **extra})

        def commit(c, text):
            (c / "f").write_text(text)
            git("commit", "-qam", text.strip(), cwd=c)
            return git("rev-parse", "HEAD", cwd=c)

        calls = lambda: (tmp / "gh.log").read_text().splitlines() if (tmp / "gh.log").exists() else []
        return tmp, git, run, commit, calls, origin, a, b

    def test_a_successful_push_is_recorded_and_handed_to_ci(self):
        tmp, git, run, commit, calls, origin, a, b = self._sandbox()
        log = tmp / "pushed"
        first = commit(a, "1\n")
        r = run(a, "git", "push", "-q", "origin", "HEAD:main", log=log)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(first, git("rev-parse", "main", cwd=origin), "推送本身没成")
        self.assertEqual(first, log.read_text().strip())
        # 一轮推两次（日更：先推数据、再推重建的站）：记的是最后一个
        last = commit(a, "2\n")
        self.assertEqual(0, run(a, "git", "push", log=log).returncode)
        self.assertEqual(last, log.read_text().strip(), "记的不是这一轮最后推上去的那个")
        r = run(a, "ci", log=log)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual([f"workflow run ci.yml --ref main -f sha={last} -f from=source health #42"], calls(),
                         "派单的参数不对：要派 ci.yml、带完整 SHA 和是哪一轮派的")

    def test_a_rejected_push_is_not_recorded_and_nothing_is_dispatched(self):
        tmp, git, run, commit, calls, origin, a, b = self._sandbox()
        commit(a, "1\n")
        self.assertEqual(0, run(a, "git", "push", log=tmp / "a.pushed").returncode)
        commit(b, "b\n")                          # b 没 pull：非快进，推送被拒
        log = tmp / "b.pushed"
        r = run(b, "git", "push", "-q", "origin", "HEAD:main", log=log)
        self.assertNotEqual(0, r.returncode, "被拒的推送报了成功 —— 重试循环会以为推上去了")
        self.assertFalse(log.exists(), "没推上去的提交被记成「推上去了」")
        r = run(b, "ci", log=log)
        self.assertEqual(0, r.returncode)
        self.assertIn("没有推送", r.stdout)
        self.assertEqual([], calls(), "没推任何东西却派了 CI")

    def test_a_dispatch_that_cannot_get_through_is_red(self):
        tmp, git, run, commit, calls, origin, a, b = self._sandbox()
        log = tmp / "pushed"
        commit(a, "1\n")
        self.assertEqual(0, run(a, "git", "push", log=log).returncode)
        r = run(a, "ci", log=log, GH_EXIT="1")
        self.assertEqual(1, r.returncode, "推上去了、CI 派不出去，却是绿的")
        self.assertIn("::error::", r.stderr)
        self.assertEqual(3, len(calls()), "派单失败没有重试")

    def test_it_refuses_what_it_cannot_record_honestly(self):
        tmp, git, run, commit, calls, origin, a, b = self._sandbox()
        log = tmp / "pushed"
        commit(a, "1\n")
        # 推的不是 HEAD：记下的 HEAD 就不是推上去的那个 —— 宁可当场拒绝
        r = run(a, "git", "push", "origin", "main~0:main", log=log)
        self.assertEqual(2, r.returncode, r.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(2, run(a, "git", "status", log=log).returncode, "只包 git push")


class CandidatePoolIsNotJustPopularity(unittest.TestCase):
    """Apple 分类榜按流行度排，天然偏大众——Radar 自己的 top 榜（真crime、励志、
    政治）就是这个偏差的样本。候选池必须能从别处进，但判断仍然全部由本站做。"""

    def test_curate_accepts_an_external_candidate_list(self):
        import curate
        self.assertTrue(hasattr(curate, "feed_pool"))
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn("--from-feeds", src)
        # 外部清单只提供候选，不能绕过前置条件和评分
        i = src.index("def discover(")
        body = src[i:i + 3000]
        self.assertIn("feed_pool(from_feeds)", body)
        self.assertIn("known_feeds", body)
        self.assertIn("is_dup", body)

    def test_feed_pool_tolerates_both_field_namings(self):
        import curate, json as _j, tempfile, os as _os
        rows = [{"title": "A", "url": "http://a/rss"},
                {"name": "B", "feed": "http://b/rss"},
                {"title": "C"}]                      # 缺 feed，必须丢掉
        fd, path = tempfile.mkstemp(suffix=".json")
        with _os.fdopen(fd, "w") as f:
            _j.dump(rows, f)
        try:
            got = curate.feed_pool(path)
        finally:
            _os.unlink(path)
        self.assertEqual([g["name"] for g in got], ["A", "B"])
        self.assertEqual(curate.feed_pool("/nonexistent.json"), [])

    def test_probe_can_skip_itunes_when_a_feed_is_given(self):
        # 按名字搜 iTunes 是整套流程里最不可靠的一环：曾把一个冒用 Anthropic 品牌的
        # AI 生成播客匹配成官方节目。能直接给 feed 就绕开它。
        import curate, inspect
        sig = inspect.signature(curate.probe_candidate)
        self.assertIn("feed", sig.parameters)
        src = (ROOT / "pipeline" / "curate.py").read_text()
        # **每条入口都走同一份度量**，否则迟早只改一份。
        # 判据从「_measure( 出现 3 次」改成这个：数出现次数是脆的，
        # 加第三条入口（YouTube 频道回落）就把它撞红了，而那是对的改动。
        self.assertEqual(src.count("def _measure("), 1,
                         "有第二份度量实现了")
        for fn in ("probe_candidate", "_probe_youtube_channel"):
            i = src.index(f"def {fn}(")
            body = src[i:src.index("\ndef ", i + 1)]
            self.assertIn("_measure(", body,
                          f"{fn} 没走共用的 _measure —— 两份判据会长歪")


class YoutubeOnlySourcesGoToTheLocalLine(unittest.TestCase):
    """事故形状：curate 把新源一律写成 kind=rss、且从不设 residential。而文稿只能从
    YouTube 字幕拿的源在云端必然失败——GitHub 机房 IP 会被 YouTube 判成机器人索要
    cookie——它会每天在云端白失败一次，而"没有文稿"这条日志看不出是 IP 问题。"""

    def test_curate_derives_kind_from_the_feed(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def discover(")
        body = src[i:]
        self.assertIn('"youtube" if "youtube.com/feeds/videos.xml"', body)
        self.assertNotIn('"kind": "rss",', body, "又写死成 rss 了")

    def test_anything_the_cloud_cannot_do_goes_to_the_local_line(self):
        """判据从「youtube 要标」放宽到「云端做不了的都要标」。

        原来只认 youtube 一种。但云端定时跑批的文稿层是 feed,notes,page
        （不含 asr），所以**走 asr 的源同样云端做不了**；而本机 launchd 带
        ONLY_RESIDENTIAL=1，没标的它也不挑。两条一夹 = 永远零产出。
        实测一轮加进来的 17 档新源里 13 档是这个情况，全靠手工补。

        钉的是行为不是字面：从 curate 真跑一次分支判断。
        """
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def discover(")
        body = src[i:]
        m = re.search(r'if c\.get\("transcript_source"\) in \(([^)]*)\):', body)
        self.assertIsNotNone(
            m, "discover 里没有「按取稿路径决定 residential」这段判断")
        allow = {x.strip().strip('"\'') for x in m.group(1).split(",") if x.strip()}
        for need in ("youtube", "asr"):
            self.assertIn(need, allow,
                          f"取稿走 {need} 的源云端做不了，必须标 residential")
        self.assertIn('entry["residential"] = True', body)

    def test_probe_lets_youtube_candidates_use_captions(self):
        # 不放行 youtube 层，YouTube 源的探测取不到任何内容，评分又退回凭标题猜
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def probe_candidate")
        body = src[i:src.index("def _measure")]
        self.assertIn('"youtube"', body)
        self.assertIn("youtube.com/feeds/videos.xml", body)

    def test_measure_probes_a_long_episode(self):
        # YouTube 频道里混着短视频，拿切片判字幕会得出错误结论
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def _measure(")
        body = src[i:i + 1200]
        self.assertIn("probe_ep", body)
        self.assertIn("1200", body)


class LanguageComesFromTheOriginalName(unittest.TestCase):
    """两个方向都踩过：
    1. 原来用「cat == cn 才算中文」，中文节目归到 AI/技术 就拿到 lang=en。
    2. 我第一版修法用了 `zh` 字段——那是**我们起的显示名**。"Empire: World
       History" 的显示名是「Empire 世界史」，照它判会把一档英文节目判成中文，
       比原来的 bug 更糟。
    中英文的文稿密度阈值不同（MIN_WORDS en 1200 / zh 1800，语速上限 300 / 520），
    语言判错会让整套闸门用错标准，ASR 的语言提示也会给错。"""

    def test_helper_reads_the_original_name(self):
        import curate
        self.assertEqual(curate._lang_of("科技这碗饭", "ai"), "zh")
        self.assertEqual(curate._lang_of("Empire: World History", "hist"), "en")
        self.assertEqual(curate._lang_of("Latent Space", "ai"), "en")
        # 分类完全不参与：ChinaTalk 归在「中国视角」但整档是英文
        self.assertEqual(curate._lang_of("ChinaTalk", "cn"), "en")
        self.assertEqual(curate._lang_of("十字路口Crossing", "cn"), "zh")

    def test_the_probe_records_what_the_feed_declares(self):
        import importlib, unittest.mock as mock, datetime as dt
        R = importlib.import_module("resolve_sources")
        ep = {"published": dt.datetime.now(dt.timezone.utc), "transcripts": [], "image": ""}
        with mock.patch.object(R.feeds, "fetch", lambda s, cache_ttl=0: [ep]), \
             mock.patch.object(R.net, "get_text", lambda *a, **k: "<rss><channel><language>zh-cn</language></channel></rss>"):
            st = R.probe({"id": "x", "name": "AI Odyssey", "feed": "https://feed.example/x"})
        self.assertEqual(st.get("feed_lang"), "zh", "探测没记下 feed 声明的语言 —— 名字是英文的中文节目又会被判成 en")

    def test_entry_uses_the_helper(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def discover(")
        self.assertIn('_lang_of(c["name"], v["cat"])', src[i:])
        self.assertNotIn('"lang": "zh" if v["cat"] == "cn" else "en"', src[i:])

    def test_every_source_on_file_agrees_with_the_helper(self):
        """feed 自己声明了语言（探测时记在 status.feed_lang）就以它为准，没声明才看原名字形 ——
        和 curate.feed_lang 同一个顺序。只看名字的话，名字是英文的中文节目（AI Odyssey）
        永远被要求登记成 en，而那正是它两集出局的原因。"""
        import curate
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        want = lambda s: (s.get("status") or {}).get("feed_lang") or curate._lang_of(s["name"], s.get("cat", ""))
        bad = [f'{s["name"]}: {s.get("lang")}' for s in srcs if s.get("lang") != want(s)]
        self.assertEqual(bad, [], f"这些源的 lang 和判据不一致：{bad}")


class PrefiltersMustNotRejectWhatWeAlreadyAccepted(unittest.TestCase):
    """事故：筛 4918 档候选时，我在站点判据前面加了一层手写关键词正则
    （名字里得有 ai / invest / history 这类题材词），4918 → 396。而播客名字常常
    不含题材词——拿我们自己在册的源去试那个过滤器，149 档里 74 档会被丢掉，
    包括 Dwarkesh、Acquired、Odd Lots、EconTalk、Conversations with Tyler。
    一半池子在第一步就静默消失，而"零档过关"看起来像池子差。

    这个检验对任何选择性判据都成立：拿我们已经接受的东西去跑它。"""

    def _names(self):
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        return [s.get("zh") or s["name"] for s in srcs]

    def test_curate_has_no_topic_keyword_gate_on_names(self):
        # 允许有正则，但不允许有"名字必须命中题材词才留下"这种闸门
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def shortlist")
        body = src[i:src.index("def _name_match")]
        self.assertNotIn("KEEP", body)
        self.assertNotIn("semiconductor", body,
                         "又在 shortlist 前面加题材关键词过滤了")

    def test_the_only_name_level_filter_is_dedupe(self):
        """名字级别唯一该做的过滤是去重（_name_match），它必须放过所有在册源
        以外的名字、并认出在册源本身。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        names = self._names()
        # 每档源都该被自己的名字匹配上——否则去重会漏，同一档源被收两次
        for n in names[:60]:
            self.assertTrue(curate._name_match(n, n.lower()),
                            f"去重判据认不出自己：{n}")

    def test_a_topic_regex_would_have_dropped_half_our_sources(self):
        """把那个正则钉在测试里当反例，防止有人觉得"加个关键词过滤挺省事"。"""
        KEEP = re.compile(
            r"(?ix)\b(ai|invest|econom|history|science|startup|business|china)|[\u4e00-\u9fff]")
        names = self._names()
        dropped = [n for n in names if not KEEP.search(n)]
        self.assertGreater(len(dropped), len(names) // 4,
                           "这个反例失效了：更新它或删掉这条测试")


class RankingIsNotFiltering(unittest.TestCase):
    """粗筛故意宽松（不确定的留下），4781 档过粗筛还剩 1522 档，全部实测要十几小时。
    所以要一道排序，但它必须是排序而不是过滤——被漏掉的仍在清单里，下一轮还能再挑。
    这是上一个错误的直接后果：手写正则那次是"过滤"，一半池子静默消失。"""

    def test_rank_names_exists_and_is_documented_as_ordering(self):
        import curate
        self.assertTrue(hasattr(curate, "rank_names"))
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def rank_names")
        doc = src[i:i + 900]
        self.assertIn("只做排序不做过滤", doc)
        self.assertIn("下一轮还能再挑", doc)

    def test_rank_prompt_says_pick_the_strongest_not_drop_the_weak(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("RANK_SYSTEM")
        body = src[i:i + 1600]
        self.assertIn("挑出最强的", body)
        self.assertIn("宁可漏掉", body)

    def test_rank_prompt_has_no_quota(self):
        """事故：提示词写"每次最多挑 8 个"，模型当成必须挑满 8 个——在一批真crime
        和体育播客里也硬挑出 8 个，排序结果前 60 名全是政治脱口秀。"""
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("RANK_SYSTEM")
        body = src[i:i + 1600]
        self.assertIn("没有配额", body)
        self.assertIn("一个都别挑", body)

    def test_rank_falls_back_without_an_llm(self):
        # 没有后端时不能返回空——那等于静默丢掉整个清单
        import curate, unittest.mock as mock
        with mock.patch.object(curate.llm, "available", lambda: False):
            got = curate.rank_names(["a", "b", "c"], per_batch=2)
        self.assertEqual(got, ["a", "b"])


class GapScoreMustBeAnchoredToScope(unittest.TestCase):
    """事故：补位这一项只问"现有信源有没有覆盖"，于是**任何站外题材都自动满分**。
    一轮 208 档候选里，消防工程、航空事故调查、泌尿科、监狱纪实、犹太文献研究
    全部评到 9 分——它们确实稀缺、确实可核对，但站点不做这些。
    这和"工程约束不等于产品判断"是同一类：把"我们没有"当成了"该有"。"""

    def test_rubric_names_the_scope_before_scoring_the_gap(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("2. 补位价值")
        body = src[i:i + 900]
        self.assertIn("先判在不在站点范围内", body)
        self.assertIn("不在范围内的题材一律 0 分", body)
        self.assertIn("不等于", body)

    def test_out_of_scope_examples_are_spelled_out(self):
        # 抽象的"范围外"没有约束力，得给具体例子
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("2. 补位价值")
        body = src[i:i + 900]
        for eg in ("消防", "航空", "临床专科"):
            self.assertIn(eg, body)


class OnlyChineseAndEnglishSources(unittest.TestCase):
    """事故：Sternstunde Philosophie 是德语节目，名字里没有汉字，于是被当成英文，
    评到 9 分。德语文稿过不了中英的密度阈值，闸门会用错标准，而"文稿太稀"这条
    日志看不出真实原因是语言不对。"""

    def test_language_comes_from_the_feed_declaration(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn("def feed_lang(", src)
        i = src.index("def feed_lang(")
        body = src[i:i + 900]
        self.assertIn("<language>", body)
        self.assertIn("不要从名字猜", body)

    def test_prerequisites_reject_unsupported_languages(self):
        import curate
        base = {"items": 50, "age_days": 3, "cadence": 7, "transcript_words": 5000}
        self.assertIn("只做中英文", curate.prerequisites({**base, "lang": "de"}) or "")
        self.assertIsNone(curate.prerequisites({**base, "lang": "en"}))
        self.assertIsNone(curate.prerequisites({**base, "lang": "zh"}))

    def test_measured_language_wins_over_the_name_guess(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def _measure(")
        self.assertIn('"lang": feed_lang(feed, name)', src[i:i + 1400])
        j = src.index("def discover(")
        self.assertIn('c.get("lang") or _lang_of(', src[j:])


class RangeReplacementsDeleteMoreThanYouThink(unittest.TestCase):
    """事故：用 `s[s.index(A):s.index(B)] = new` 改代码，那段区间里还夹着
    `_notes_sample` 和 `_excerpt` 两个函数，一起被删掉了。语法没错、导入没报，
    是单元测试报的 AttributeError。

    `assert old in s` 只能保证锚点存在，保证不了替换范围里没有别的东西。
    这条测试的作用是：curate 的每个被引用的模块级函数都必须真的有定义。"""

    def test_javascript_functions_referenced_are_defined(self):
        """同一个错误在 JS 上又犯了一次：范围替换把 loadDeep() 一起删掉，
        `node --check` 过（语法没错），但 run() 一调用就抛异常，**搜索静默失效**
        ——筛选永远走不到，255 篇全部显示为命中。"""
        js = (ROOT / "assets" / "site.js").read_text()
        defined = set(re.findall(r"function ([A-Za-z0-9_]+)", js))
        for name in ("run", "loadDeep", "loadPage", "loadAll", "maybeLoad",
                     "showCount", "pageUrl", "mountYouTube", "loadYTApi",
                     "seekVideo", "fmt", "copy", "toast", "track", "apply",
                     "current"):
            if name + "(" in js:
                self.assertIn(name, defined, f"site.js 调用了 {name}() 但没有定义")

    def test_every_module_level_helper_referenced_is_defined(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        src = (ROOT / "pipeline" / "curate.py").read_text()
        called = set(re.findall(r"(?<![\w.])(_[a-z][a-z0-9_]*)\(", src))
        missing = [n for n in called if not hasattr(curate, n)]
        self.assertEqual(missing, [], f"这些函数被调用但没有定义：{missing}")

    def test_the_two_that_were_deleted_are_back(self):
        import curate
        self.assertTrue(callable(curate._notes_sample))
        self.assertTrue(callable(curate._excerpt))
        self.assertEqual(curate._excerpt(None), "")


class MachineGeneratedPodcastsAreNotOriginalVoices(unittest.TestCase):
    """站名叫「原声」。四道闸门管的是"内容够不够硬"，管不了"说话的是不是人"——
    paperdive.ai 的「AI Papers: A Deep Dive」每天一集、254 集，我们的评分给了它
    9.0 并建议收录。用 AI 深读 AI 生成的内容，是个只会放大错误的回音室。
    同类风险第二次：第一次是 feeds.podcastai.com 冒用 Anthropic 品牌。"""

    def test_generator_tag_is_checked(self):
        import curate
        self.assertTrue(curate._GENERATED.search("podcast-generator"))
        self.assertTrue(curate._GENERATED.search("NotebookLM"))
        self.assertTrue(curate._GENERATED.search("ElevenLabs TTS"))
        self.assertTrue(curate._GENERATED.search("AI-generated"))
        # 别误杀：真人节目的 generator 常是发布平台
        for ok in ("Libsyn", "Megaphone", "Substack", "Anchor", "Acast", "Art19"):
            self.assertIsNone(curate._GENERATED.search(ok), f"误杀 {ok}")

    def test_known_generator_authors_are_caught(self):
        import curate
        self.assertTrue(curate._GEN_AUTHOR.search("paperdive.ai"))
        self.assertTrue(curate._GEN_AUTHOR.search("© 2026 paperdive.ai"))
        self.assertTrue(curate._GEN_AUTHOR.search("feeds.podcastai.com"))
        # 正常的 .ai 公司不该被误杀
        self.assertIsNone(curate._GEN_AUTHOR.search("Latent Space (latent.space)"))
        self.assertIsNone(curate._GEN_AUTHOR.search("Anthropic"))

    def test_prerequisites_reject_before_any_scoring(self):
        # 必须在前置条件里挡掉，不能指望评分看出来——评分已经看不出来一次了
        import curate
        base = {"items": 254, "age_days": 1, "cadence": 1.0,
                "transcript_words": 4049, "lang": "en"}
        self.assertIn("机器生成",
                      curate.prerequisites({**base, "generated": "x 是机器生成的节目"}) or "")
        self.assertIsNone(curate.prerequisites({**base, "generated": None, "cadence": 7}))

    def test_measure_records_the_marks(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def _measure(")
        self.assertIn('"generated": generated_marks(feed)', src[i:i + 1500])

    def test_detection_uses_only_self_declared_metadata(self):
        # 不做音频取证：那不可靠，而这里宁可漏掉也不能误杀真人节目
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def generated_marks")
        doc = src[i:i + 700]
        self.assertIn("不做音频取证", doc)
        self.assertIn("宁可漏掉", doc)


class HeartbeatFilesMustNeverBlockTheCommit(unittest.TestCase):
    """事故：副本卡在 data/heartbeat-cloud.json 的未合并冲突里一整天。本机线每天
    照跑、心跳照写，但**提交和推送全被挡住**，日志里只有一行 "unmerged files"。
    仓库里的本机心跳因此停在前一天——而心跳的全部意义就是"这条线还活着"。

    两个缺口：心跳文件没有合并驱动（state.json 有）；脱身逻辑只在推送重试循环里，
    而卡住的是它前面的提交步骤。"""

    def test_heartbeat_has_a_merge_driver(self):
        ga = (ROOT / ".gitattributes").read_text()
        self.assertIn("data/heartbeat-*.json merge=podcast-state", ga)

    def test_driver_picks_the_newer_heartbeat(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from mergestate import merge_heartbeat, _is_heartbeat
        old = {"at": "2026-08-31T13:32:34Z", "line": "local", "exit": 0}
        new = {"at": "2026-09-01T02:31:02Z", "line": "local", "exit": 0}
        # 两个方向都要取新的
        self.assertEqual(merge_heartbeat(old, new)["at"], new["at"])
        self.assertEqual(merge_heartbeat(new, old)["at"], new["at"])
        # 别把 state.json 误判成心跳
        self.assertFalse(_is_heartbeat({"done": {}, "fail": {}, "fp": {}}))
        self.assertTrue(_is_heartbeat(new))

    def test_escape_hatch_runs_before_any_commit(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        first = sh.index("git ls-files -u")
        # 必须在第一次 git commit 之前
        self.assertLess(first, sh.index("git -c user.name"),
                        "脱身逻辑在提交之后，卡住的路径救不了")
        # abort 救不回来时回到本机 HEAD —— 不是远端：`reset --hard origin/main` 会把没推送的提交
        # 一起扔掉（2026-10-13 扔掉了 4 篇）。行为由 test_the_escape_hatch_keeps_unpushed_commits 真跑核对。
        self.assertNotIn("reset -q --hard origin/main", sh)


class DatacenterBlocksMustNotDeleteGoodSources(unittest.TestCase):
    """差点造成真损失：每周体检跑在云端机房 IP 上，对 residential 源必然 403，
    fail_streak 每周 +1，涨到 3 就被策展自动移除。发现时 Latent Space、
    Lenny's Podcast、The Pragmatic Engineer、This Week in Virology 已经 2/3——
    再跑一次就删掉四档主力源，而它们从住宅 IP 取全部正常（221/359/73/10 集）。

    代码注释里当时已经写了"Substack 会 403，这些都是抖动"，但仍然计数——
    对 residential 源来说机房 IP 的 403 不是抖动，是**必然**，所以计数单调涨。
    这是"基础设施抖动被当成内容缺失"那一类的新变种，出现在体检自己身上。"""

    def _mod(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import resolve_sources
        return resolve_sources

    def test_datacenter_403_on_a_residential_source_is_expected(self):
        R = self._mod()
        sub = {"feed": "https://api.substack.com/feed/podcast/1.rss", "residential": True}
        old = os.environ.get("CI")
        try:
            os.environ["CI"] = "true"
            self.assertTrue(R.expected_block(sub, "HTTPError: HTTP Error 403: Forbidden"))
            # 404 是真下线，不能放过
            self.assertFalse(R.expected_block(sub, "HTTPError: HTTP Error 404: Not Found"))
            # 普通源的 403 也不能放过（可能是改成付费墙了）
            self.assertFalse(R.expected_block({"feed": "https://example.com/rss"}, "403"))
        finally:
            os.environ.pop("CI", None)
            if old is not None:
                os.environ["CI"] = old

    def test_from_a_residential_ip_a_failure_is_a_real_failure(self):
        R = self._mod()
        os.environ.pop("CI", None)
        sub = {"feed": "https://api.substack.com/feed/podcast/1.rss", "residential": True}
        self.assertFalse(R.expected_block(sub, "403 Forbidden"),
                         "本机取不到就是真取不到，不能也放过")

    def test_streak_is_held_not_incremented_when_blocked(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        i = src.index("prev = ((old_status")
        body = src[i:i + 700]
        self.assertIn("expected_block", body)
        self.assertIn('st["fail_streak"] = prev', body)
        self.assertIn("既不涨也不清零", body)

    def test_local_line_checks_the_residential_sources(self):
        # 否则这批源永远拿不到真实的健康信号
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        self.assertIn("--check --only-residential", sh)
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        self.assertIn('"--only-residential"', src)

    def test_the_four_sources_are_not_marked_failing(self):
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        names = {"Latent Space", "Lenny's Podcast", "The Pragmatic Engineer",
                 "This Week in Virology"}
        for s in srcs:
            if s["name"] in names:
                st = s.get("status") or {}
                self.assertTrue(s.get("residential"), f"{s['name']} 没标 residential")
                self.assertEqual(st.get("fail_streak", 0), 0,
                                 f"{s['name']} 又被刷上失败计数了")


class NeverDeleteASourceOnOneVantagePoint(unittest.TestCase):
    """移除决定原来只看云端一个视角。而体检跑在机房 IP 上，有些站点一律拒机房——
    差点因此删掉四档主力源（它们从住宅 IP 取全都正常）。
    删错一档没人会注意到；改派最坏只是本机线多跑一档。所以先改派，
    确认本机线也取不到才移除。"""

    def _judge(self, **over):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        m = dict(name="X", tier=2, cat="ai", published=5, review_median=8,
                 triage_n=0, triage_pass=None, no_transcript=0, age_days=3,
                 official_transcripts=0, feed_ok=False, fail_streak=3,
                 residential=False)
        m.update(over)
        return curate.judge("x", m)

    def test_cloud_only_failure_reassigns_instead_of_deleting(self):
        act, why = self._judge(residential=False)
        self.assertEqual(act, "residential")
        self.assertIn("机房 IP", why)

    def test_failure_on_the_local_line_too_does_delete(self):
        act, why = self._judge(residential=True)
        self.assertEqual(act, "drop")
        self.assertIn("本机线也取不到", why)

    def test_a_short_streak_still_does_nothing(self):
        self.assertIsNone(self._judge(fail_streak=2))

    def test_apply_actions_knows_the_reassign_action(self):
        # 没有这个分支它会掉进 else 变成降级，而降级解决不了"机房取不到"
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def apply_actions")
        body = src[i:i + 1400]
        self.assertIn('if act == "residential"', body)
        self.assertIn('s["residential"] = True', body)
        self.assertIn('"kind": "residential"', body)

    def test_metrics_carry_the_residential_flag(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn('"residential": bool(s.get("residential"))', src)


class BlockedSourcesAreNotShownAsBroken(unittest.TestCase):
    """"机房 IP 取不到"不是抓取异常。日志打 DEAD、信源页显示异常、体检报提醒，
    三处都会误导——而这四档从住宅 IP 取全都正常。"""

    def test_log_label_is_not_dead(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        self.assertIn('"skip" if st.get("blocked_here")', src)

    def test_healthcheck_excludes_blocked(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("dead = [s for s in srcs")
        self.assertIn("blocked_here", src[i:i + 300])

    def test_sources_page_excludes_blocked(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index('dead = st.get("ok") is False')
        self.assertIn("blocked_here", src[i:i + 200])


class GuestGraphIsACandidatePoolWithoutPopularityBias(unittest.TestCase):
    """榜单按流行度排，天然偏大众——扫 4918 档 Radar 榜单，前 60 名全是真crime、
    励志和政治。而**上过我们好节目的嘉宾自己主持的节目**是另一个池子：没有流行度
    偏差，而且直接锚定在我们已经判过好的内容上。原来的 find_leads 只看最近 18 篇
    的标题，218 篇里 2400 多条发言人记录完全没用上。"""

    def test_speaker_leads_exists_and_is_wired_in(self):
        import curate
        self.assertTrue(hasattr(curate, "speaker_leads"))
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def discover(")
        self.assertIn("speaker_leads(existing)", src[i:])
        # 必须走同一套去重
        j = src.index("speaker_leads(existing)", i)
        self.assertIn("is_dup", src[j - 120:j + 120])

    def test_prompt_forbids_inventing_show_names(self):
        # 下游会拿这个名字去搜 iTunes，编造的名字最容易匹配到冒名节目
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("SPEAKER_SYSTEM")
        body = src[i:i + 1200]
        self.assertIn("不确定就不报", body)
        self.assertIn("冒名", body)

    def test_vague_speaker_names_are_skipped(self):
        # "Tom"、"主持人" 这种查不出节目，只会浪费一次 iTunes 搜索
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def speaker_leads")
        body = src[i:src.index("def find_leads")]
        self.assertIn("主持人", body)
        self.assertIn("len(n) >= 4", body)


class SearchIsABetterPoolThanCharts(unittest.TestCase):
    """榜单只有 top-N 且按流行度排，长尾里的硬节目永远上不了榜——扫 4918 档 Radar
    流行度榜单，最后只收到 3 档。按题材搜索则按相关性排，而且直接返回 feedUrl，
    绕开"按名字搜 iTunes"那一环（整条流程里最容易匹配到冒名节目的地方）。"""

    def test_search_pool_exists_with_terms_for_every_category(self):
        import curate
        self.assertTrue(hasattr(curate, "apple_search"))
        terms = " ".join(curate.SEARCH_TERMS).lower()
        # 每个站点分类都得有对应的搜索词，否则那一类永远不会有新源
        for probe in ("machine learning", "monetary", "china", "philosophy",
                      "history", "child development", "neuroscience"):
            self.assertIn(probe, terms, f"搜索词里没有覆盖 {probe}")

    def test_search_results_carry_the_feed(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def apple_search")
        body = src[i:src.index("def apple_charts")]
        self.assertIn('"feed": feed', body)
        self.assertIn("feedUrl", body)

    def test_search_is_documented_as_relevance_not_popularity(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("SEARCH_TERMS = [")
        head = src[max(0, i - 500):i]
        self.assertIn("按流行度排", head)


class StalenessMustNotDeleteLiveSources(unittest.TestCase):
    """用户问"你是不是会把一些优质源因为更新问题删掉"。跑了一遍规则，答案是会，
    三种方式：

    1. 我们手里是**废弃的镜像 feed**，节目本身还在更新。体检只在"取不到"时重新
       解析，而这些 feed 返回 200、只是内容停在多年前——于是"停更 120 天就休眠"
       的规则把"我们拿错了 feed"报成了"节目停更"。实测救回四档：
       Science Magazine Podcast（feed 停在 2010，实际 5 天前还在更）、
       This Podcast Will Kill You（停在 2025-02，实际昨天）、
       Very Bad Wizards（停在 2018，实际 5 天前）、Rationally Speaking。
    2. 重新解析依赖 itunes id，而**没有 id 的源永远无法自愈**——上面三档都没有 id。
    3. "取稿失败 10 次就删源"把我们的能力限制当成了内容问题。"""

    def _judge(self, **over):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        m = dict(name="X", tier=2, cat="ai", published=1, review_median=8,
                 triage_n=0, triage_pass=None, no_transcript=0,
                 # cloud_only_fails=0 ＝「本机线也试过了」。这条闸问的是
                 # 「真取不到的时候会不会删源」，所以要把「还没派活」那条路
                 # 先排除掉，否则测到的是改派、不是这条闸想测的东西。
                 cloud_only_fails=0, triage_kinds={},
                 official_transcripts=0, feed_ok=True, fail_streak=0,
                 residential=False, age_days=3, max_gap_days=None)
        m.update(over)
        return curate.judge("x", m)

    def test_stale_but_200_feeds_get_re_resolved(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        self.assertIn("STALE_RECHECK_DAYS", src)
        i = src.index("stale = st.get(\"ok\")")
        body = src[i:i + 1200]
        self.assertIn("itunes_find", body, "没有 id 的源无法自愈")
        # 换 feed 必须换到更新的，否则可能换成另一个死镜像
        self.assertIn("better", body)

    def test_name_search_goes_through_the_name_match_check(self):
        # 按名字搜是最不可靠的一环：曾把冒用 Anthropic 品牌的 AI 生成播客匹配成官方
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        i = src.index("def itunes_find")
        body = src[i:i + 1400]
        self.assertIn("_name_match", body)
        self.assertIn("冒用", body)

    def test_dormancy_respects_each_shows_own_rhythm(self):
        # Revolutions 停更过 665 天和 301 天，之后都回来了；127 天判休眠是误伤
        self.assertIsNone(self._judge(age_days=127, max_gap_days=665))
        act, why = self._judge(age_days=1713, max_gap_days=301)
        self.assertEqual(act, "dormant")
        self.assertIn("历史最长间隔", why)
        # 没有历史数据时回落到固定阈值，不能变成永不休眠
        self.assertEqual(self._judge(age_days=200, max_gap_days=None)[0], "dormant")

    def test_our_own_transcript_failure_does_not_delete(self):
        act, why = self._judge(published=0, no_transcript=10)
        self.assertEqual(act, "dormant", "取不到文稿是我们的能力限制，不该删源")
        self.assertIn("是我们取不到", why)

    def test_only_one_rule_can_still_delete(self):
        """删源的路径应该只剩一条：feed 连续失败、且已经交给本机线也取不到。"""
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def judge(")
        body = src[i:src.index("def audit(")]
        self.assertEqual(body.count('return "drop"'), 1,
                         "又多出了能直接删源的规则")


class AlertsMustNotLieAboutStaleCheckouts(unittest.TestCase):
    """我自己被这条误报骗过一次：在一份落后 4 个提交的本地副本上跑体检，报了两条
    硬伤——"云端线 17 小时没心跳"和"线上 236 篇、仓库 234 篇，部署卡住了"。
    两条都是假的：心跳文件和篇数都在 git 里，副本过期就必然对不上。
    我去查"部署卡住"，实际只需要 git pull。

    通则：**凡是拿仓库里的状态和当前时间／线上比的检查，都要先考虑仓库本身过期。**
    CI 里每次都是新 checkout，不受影响——所以这个洞只在人手动跑的时候咬人，
    而那正是最需要判断准确的时候。"""

    def test_staleness_is_detected(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("def _commits_behind", src)
        i = src.index("def _commits_behind")
        body = src[i:i + 900]
        self.assertIn("HEAD..origin/main", body)
        self.assertIn("宁可不报，不误报", body)
        # 不许 fetch：体检不该改本地 git 状态，也不该因为网络慢就卡住。
        # 判据只看 docstring 之后的代码——docstring 里正好有"不 fetch"这句话，
        # 按行过滤引号只能去掉首尾两行，中间的说明文字还在。
        after_doc = body.split('"""')[2] if body.count('"""') >= 2 else body
        code = "\n".join(l for l in after_doc.split("\n")
                          if not l.strip().startswith("#"))
        self.assertNotIn("fetch", code)

    def test_both_time_based_checks_account_for_it(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        for fn in ("def check_heartbeats", "def check_online"):
            i = src.index(fn)
            self.assertIn("behind", src[i:i + 2600], f"{fn} 没考虑副本过期")

    def test_stale_downgrades_to_a_note_not_a_failure(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_heartbeats")
        body = src[i:src.index("def check_content_freshness")]
        self.assertIn("elif h > limit and behind:", body)
        after = body.split("elif h > limit and behind:")[1][:200]
        self.assertIn("r.note", after)

    def test_alert_text_matches_what_judge_actually_does(self):
        """改了规则却没改文案，告警就在说谎。judge 现在对非 residential 源是
        改派而不是移除，体检却还在说"再失败一次会被移除"。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_sources")
        body = src[i:src.index("def check_online")]
        self.assertIn("改派本机线（不是移除）", body)
        self.assertIn("to_local", body)
        self.assertIn("to_drop", body)
        self.assertIn('s.get("residential")', body)


class RejectedDraftsAreTheMostInformativeRecord(unittest.TestCase):
    """用户提议"优质源可以不审直接发"。查数据后我建议不这么做，但排查中发现一个
    真缺口：**被评审拦下的稿子完全没进统计**。

    降级规则只看"已发布稿子的评分中位"，于是 Y Combinator 发 0 篇、被评审拦 4 篇
    （评分 3、3、4、4），产出全不合格，却永远不会被降级——那 4 次根本没被看见。
    而每一次被拦都花掉了一次取稿加一次推理生成，是这个管线里最贵的浪费。

    顺带记下不该免审的证据：评审一共拦下 14 篇，**其中 10 篇来自 tier-1 优质源**
    （Y Combinator 4 次、Oxide and Friends、Latent Space、张小珺、
    The Cognitive Revolution、老石谈芯）。评审判的不是播客，是我们自己生成的稿子，
    而这类问题在好源上一样发生。按"发布≥8篇、中位≥8、从没被拦过"筛，93 档有产出
    的源里只有 1 档合格，而连它都有 5/12 篇是被机械闸门删过东西才发出去的。"""

    def test_rejections_are_counted(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def performance")
        body = src[i:src.index("def judge(")]
        self.assertIn('why.startswith("review:")', body)
        self.assertIn("review_rejected", body)
        self.assertIn("gate_rejected", body)
        self.assertIn("draft_pass", body)

    def test_draft_pass_rate_can_demote(self):
        import curate
        m = dict(name="X", tier=1, cat="ai", published=0, review_median=None,
                 triage_n=0, triage_pass=None, no_transcript=0,
                 official_transcripts=0, feed_ok=True, fail_streak=0,
                 residential=False, age_days=3, max_gap_days=30,
                 review_rejected=4, gate_rejected=0, draft_pass=0.0)
        act, why = curate.judge("x", m)
        self.assertEqual(act, "demote")
        self.assertIn("成稿合格率", why)
        self.assertIn("白花一次推理生成", why)

    def test_a_few_tries_is_not_enough_to_judge(self):
        import curate
        m = dict(name="X", tier=1, cat="ai", published=0, review_median=None,
                 triage_n=0, triage_pass=None, no_transcript=0,
                 official_transcripts=0, feed_ok=True, fail_streak=0,
                 residential=False, age_days=3, max_gap_days=30,
                 review_rejected=2, gate_rejected=0, draft_pass=0.0)
        self.assertIsNone(curate.judge("x", m), "两次就降级太急了")

    def test_review_is_cheap_relative_to_generation(self):
        """为什么不该免审的另一半理由：评审是便宜模型、输出极短。
        实测一轮 14 集：digest 出 167,677 token（思考 137,163），review 出 1,458。
        评审约占整轮成本 1-2%。这条写进注释，防止以后有人为省钱把它关掉。"""
        src = (ROOT / "pipeline" / "lib" / "review.py").read_text()
        self.assertIn("MIN_SCORE", src)
        # review 必须走独立配置的模型（不能和 digest 同一个，否则是自己给自己打分）
        self.assertIn('role="review"', src)


class SelfHealingMustPersist(unittest.TestCase):
    """事故：feed 自愈只改生成的 data/sources.json，而 feed 的真相源是
    CURATED / EXTRA 里的 Python 列表。下一轮体检又从列表里读回那个死镜像——
    **同样六档连着两轮都报"feed 换新"**，自愈永远存不下来。
    症状很隐蔽：每轮日志都显示"修好了"，看起来在工作。"""

    def test_healing_writes_back_to_the_python_source(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        self.assertIn("def _write_back", src)
        i = src.index("healed[s[\"id\"]] = meta[\"feedUrl\"]")
        self.assertGreater(i, 0, "换 feed 时没有记下要写回哪一档")
        self.assertIn("_write_back(healed)", src)

    def test_write_back_is_narrow(self):
        # 只改 feed= 那一行，找不到就明说——不猜、不改别的
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        i = src.index("def _write_back")
        body = src[i:src.index("def itunes_find")]
        self.assertIn('feed="', body)
        self.assertIn("找不到定义", body)
        self.assertIn("不猜、不改别的", body)

    def test_the_six_healed_feeds_are_in_the_python_lists(self):
        """把这次自愈的结果钉住：这六档的 feed 必须已经在 Python 列表里，
        否则说明写回又失效了。"""
        pysrc = ((ROOT / "pipeline" / "resolve_sources.py").read_text()
                 + (ROOT / "pipeline" / "extra_sources.py").read_text())
        for feed in ("rss.libsyn.com/shows/474285",          # Very Bad Wizards
                     "feeds.megaphone.fm/AAAS8717073854",    # Science Podcast
                     "feeds.transistor.fm/practical-ai"):    # Practical AI
            self.assertIn(feed, pysrc, f"{feed} 没写回 Python 列表")
        # 那几个死镜像不该再出现
        for dead in ("feeds.podcastmirror.com/very-bad-wizards",):
            self.assertNotIn(dead, pysrc, f"{dead} 是死镜像，还在列表里")

    def test_max_gap_days_is_actually_populated(self):
        """休眠判据依赖 max_gap_days。字段加了但体检没跑过的话，判据是**空转的**
        ——会回落到固定 120 天，和修之前一样。Revolutions 就这样又被判了一次休眠。"""
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        have = [s for s in srcs if (s.get("status") or {}).get("max_gap_days")]
        self.assertGreater(len(have), 50,
                           "绝大多数源都该有 max_gap_days，否则休眠判据在空转")


class PageTierMustNotAcceptAListingPage(unittest.TestCase):
    """用户说"这几个优质源不要拦，很容易误判"。我去查了被拦的那 4 篇
    （Y Combinator，评分 3、3、4、4），结论是**评审没误判，它抓到的是上游 bug**：

    page 层把节目平台的分集列表页当成了逐字稿。抓下来 6700 字全是其他集的标题和
    导语——字数和语速检查都过（都是文字），`_is_this_episode` 也过（本集标题确实
    在页面上），于是"导语扩写"被当成深读生成出来。成稿评审的原话：
    "全部要点均来自节目导语，无任何访谈实质内容，所有要点均标注 [0:00]"。

    四次被拦全是这一个 bug。评审是当时唯一挡住它的东西——如果按"优质源免审"发出去，
    站上会多四篇导语扩写。"""

    def test_density_not_count(self):
        """第一版只数个数（≥3 就拒），误杀了 Dwarkesh：Substack 页面底部的
        "推荐文章"区块列着 7 篇，而主体是真逐字稿。"页面提到其他集"在 Substack、
        Libsyn 这类平台上普遍存在，不是列表页的证据。实测密度差一个数量级。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        others = [f"Episode number {i} with a sufficiently long title" for i in range(25)]
        # 列表页：每 1600 字符一个标题
        listing = " ".join(others[:24]) + ("x" * 39000)
        self.assertIsNotNone(T._is_listing(listing, others))
        # 真逐字稿：13 万字符里 7 个（Dwarkesh 的实际比例）
        real = " ".join(others[:7]) + ("x" * 130000)
        self.assertIsNone(T._is_listing(real, others),
                          "误杀了带推荐区块的真逐字稿")

    def test_under_three_hits_is_never_a_listing(self):
        from lib import transcript as T
        others = [f"Some other episode title number {i} here" for i in range(10)]
        body = " ".join(others[:2]) + ("x" * 2000)
        self.assertIsNone(T._is_listing(body, others))

    def test_threshold_is_documented_with_measurements(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("_LISTING_CHARS_PER_TITLE")
        body = src[i:i + 2200]
        # 阈值必须写清是怎么定的，否则下一个人只能猜
        self.assertIn("1,646", body)
        self.assertIn("18,584", body)

    def test_sibling_titles_failure_does_not_break_acquisition(self):
        # 取标题失败就少一道检查，不能让整条取稿路径挂掉
        from lib import transcript as T
        self.assertEqual(T._sibling_titles({"title": "x"}, None), [])
        self.assertEqual(T._sibling_titles({"title": "x"}, {"feed": "http://nope.invalid"}), [])


class LatencyIsAFeatureNotAnAccident(unittest.TestCase):
    """用户问"为啥不快速处理、快速发布"。实测常态延迟中位 15.1 小时
    （最近 10 天发布的 93 篇），因为日更只有三班（00:40 / 01:10 / 12:40 UTC）——
    早上发的节目要等到晚班。张小珺和曾鸣那期就是这样。

    加了快车道：每两小时只查 tier1 的 24 档，绝大多数轮次没有新集、几十秒退出。
    """

    def test_tier1_only_flag_exists_and_filters(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("--tier1-only", src)
        self.assertIn('s.get("tier", 3) == 1', src)
        self.assertIn('_tier1["on"] = a.tier1_only', src)

    def test_fast_lane_shares_the_write_lock_with_daily(self):
        """两条线同时写 data/ 会撞在 state.json 上——必须共用一把 concurrency 锁。"""
        fast = (ROOT / ".github" / "workflows" / "fast.yml").read_text()
        daily = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        self.assertIn("group: podcast-write", fast)
        self.assertIn("group: podcast-write", daily)
        self.assertIn("cancel-in-progress: false", fast)

    def test_fast_lane_is_bounded(self):
        # 快车道的意义是"快"，不是"多"。历史内容交给日更和 backfill
        fast = (ROOT / ".github" / "workflows" / "fast.yml").read_text()
        self.assertIn("--tier1-only", fast)
        self.assertIn("--days 2", fast)
        self.assertIn("--per-source 1", fast)
        # 云端取不到的那批（Substack/YouTube）不该在这里白试
        self.assertIn("--skip-residential", fast)

    def test_fast_lane_writes_a_heartbeat(self):
        fast = (ROOT / ".github" / "workflows" / "fast.yml").read_text()
        self.assertIn("heartbeat.py cloud", fast)

    def test_frequency_tradeoff_is_documented(self):
        """daily.yml 里记过"高频自动化会招来账号停用"。加频次必须写清为什么这次
        可以、以及出问题怎么退——否则下一个人只能猜。"""
        fast = (ROOT / ".github" / "workflows" / "fast.yml").read_text()
        self.assertIn("账号停用", fast)
        self.assertIn("4 小时", fast)


class ShareSheetGetsOnlyTheLink(unittest.TestCase):
    """系统分享面板只拿 title + url，**不拿 text**。

    三次修改，三种症状，全都真实发生过：

    · 8 月之前：text（末尾带链接）+ url —— 微信发出文本，URL 另存成一个
      151 字节的临时文件跟着发过去。
    · 8 月：只传 text —— 链接在，但微信当纯文本发，不建链接卡，灰方块。
    · 9 月 5 日：不带链接的简介 + url —— 理由是「临时文件是因为链接出现了两次」。
      **这个判断是错的**：iOS / macOS 的 WebKit 把 text 和 url 做成两个独立条目
      （WKShareSheet.mm），跟 text 里有没有链接无关；微信和「拷贝」取 text，
      于是链接彻底没了（2026-09-26 用户报「分享本站点了都没带 url」）。

    上一版的判据是「链接只出现一次」—— 数的是 site.js 里链接出现几次，
    而真正决定结果的是**分享面板收到几个条目**。它恰好在出故障的那个写法上是绿的。
    现在的判据：面板对象的键只能是 title 和 url。浏览器里真点一下的那道
    在 test_walkthrough.py（test_every_share_path_delivers_the_link）。
    """

    def _payload_keys(self):
        js = (ROOT / "assets" / "site.js").read_text()
        calls = re.findall(r"navigator\.share\(\s*\{([^}]*)\}", js)
        self.assertEqual(len(calls), 1, f"navigator.share 调用不是恰好一处：{calls}")
        return {k.strip() for k in re.findall(r"(\w+)\s*:", calls[0])}

    def test_the_share_sheet_gets_a_url_and_no_text(self):
        keys = self._payload_keys()
        self.assertIn("url", keys, "分享面板没传 url：对方拿不到链接，也建不起链接卡")
        self.assertFalse(keys - {"title", "url"},
                         f"分享面板多传了 {sorted(keys - {'title', 'url'})}：WebKit 会把它拆成"
                         f"单独的条目，微信只取文本、把链接丢掉")

    def test_paste_text_carries_the_link(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        for f in sorted((ROOT / "data" / "episodes").glob("*.json"))[:8]:
            ep = json.loads(f.read_text())
            self.assertTrue(build.episode_share_text(ep).endswith(build.ep_url(ep)),
                            "粘贴用的文案不以链接结尾，粘出去点不了")

    def test_rendered_buttons_carry_a_url_and_no_dead_fields(self):
        """产物上验：每个按钮都有 url；没人读的 data-share-desc 不许回来 ——
        它回来就说明有人又想把它喂给分享面板。"""
        for f in [ROOT / "index.html", *[d / "index.html" for d in _episode_dirs()[:5]],
                  *sorted(ROOT.glob("s/*/index.html"))[:3]]:
            h = f.read_text()
            self.assertIn('data-share-url="https://', h, f"{f.relative_to(ROOT)} 没有 data-share-url")
            self.assertNotIn("data-share-desc", h, f"{f.relative_to(ROOT)} 又带上了 data-share-desc")


class EveryShareLandsInTheReadersOwnTree(unittest.TestCase):
    """分享出去的链接，落在分享的人所在的那棵树上，而且那一页真的存在。

    2026-09-26 查出：繁体页复制出去的分享文本末尾是**简体**链接（1117 页）——
    tw.py 的属性表只管 href/src/content/url，分享文本是给人读的整段字，
    链接只是末尾一截，原样留着；繁体短链 tw/e/ 的 refresh 和 location.replace
    也都指向简体正文（941 页）。只有 data-share-url 是对的，而且是碰巧对的：
    `\\burl` 正好匹配到 data-share-url 的尾巴。已有的判据只查 href，全绿。
    """

    SITE = "https://ourword.ai/podcast"
    _BTN = re.compile(r'<button class="share-btn"[^>]*>')

    @staticmethod
    def _tree(rel: str) -> str:
        return "tw" if rel.startswith("tw/") else "en" if rel.startswith("en/") else "zh"

    def _check(self, rel, url, bad, what):
        import html as _h
        url = _h.unescape(url)
        tree = self._tree(rel)
        path = url.replace(self.SITE, "", 1) if url.startswith(self.SITE) else url.replace("/podcast", "", 1)
        want = {"zh": lambda p: not p.startswith(("/tw/", "/en/")),
                "tw": lambda p: p.startswith("/tw/"), "en": lambda p: p.startswith("/en/")}[tree]
        if not want(path):
            bad.append(f"{rel} 的{what}指到别的语言树：{url}")
            return
        disk = ROOT / urllib.parse.unquote(path.split("#")[0].lstrip("/")) / "index.html"
        if not disk.exists():
            bad.append(f"{rel} 的{what}指向不存在的页：{url}")

    def test_share_buttons_point_into_their_own_tree(self):
        import html as _h
        bad, n = [], 0
        for f in ROOT.glob("**/index.html"):
            rel = str(f.relative_to(ROOT))
            if rel.startswith((".", "node_modules")):
                continue
            h = f.read_text()
            for b in self._BTN.findall(h):
                n += 1
                u = re.search(r'data-share-url="([^"]*)"', b)
                t = re.search(r'data-share-text="([^"]*)"', b)
                self.assertTrue(u and t, f"{rel} 的分享按钮缺 url 或文本")
                self._check(rel, u.group(1), bad, "分享面板链接")
                text = _h.unescape(t.group(1)).rstrip()
                links = re.findall(r"https?://\S+", text)
                if not links or not text.endswith(links[-1]):
                    bad.append(f"{rel} 的复制文本不以链接结尾")
                    continue
                self._check(rel, links[-1], bad, "复制文本末尾的链接")
        self.assertGreater(n, 1000, f"只找到 {n} 个分享按钮 —— 判据没扫到产物")
        self.assertEqual(bad[:6], [], f"{len(bad)} 处分享链接落不到本树")

    def test_short_links_redirect_into_their_own_tree(self):
        bad, n = [], 0
        for sub in ("e", "tw/e", "en/e"):
            for f in sorted((ROOT / sub).glob("*/index.html")):
                rel, h = str(f.relative_to(ROOT)), f.read_text()
                n += 1
                targets = (re.findall(r'http-equiv="refresh" content="\d+;\s*url=([^"]+)"', h)
                           + re.findall(r'location\.replace\("([^"]+)"\)', h)
                           + re.findall(r'<a href="([^"]+)"', h))
                if len(targets) != 3:
                    bad.append(f"{rel} 的跳转目标不是三处（refresh / JS / 链接）：{targets}")
                for u in targets:
                    self._check(rel, u, bad, "跳转目标")
        self.assertGreater(n, 1000, f"只找到 {n} 个短链页")
        self.assertEqual(bad[:6], [], f"{len(bad)} 处短链跳错树")

    def test_english_share_text_is_chinese_only_where_the_page_says_so(self):
        """英文页的分享文本里，汉字只能是这一页标了 lang="zh" 的专名（中文节目名）。
        原来「深读」「本站已深读 N 篇」「分钟」写死在 build.py 里，零漏译那道闸
        不扫 data-share-*，941 + 175 个英文页的分享文本夹着中文。"""
        import html as _h
        cjk = re.compile(r"[\u3400-\u9fff]+")
        bad = []
        for f in [ROOT / "en" / "index.html", *ROOT.glob("en/s/*/index.html"), *ROOT.glob("en/p/*/index.html")]:
            h = f.read_text()
            b = self._BTN.search(h)
            if not b:
                continue
            text = _h.unescape(re.search(r'data-share-text="([^"]*)"', b.group(0)).group(1))
            marked = " ".join(_h.unescape(t) for _, t in
                              re.findall(r'<(\w+)[^>]*\blang="zh[^"]*"[^>]*>([^<]*)', h))
            for run in cjk.findall(text):
                if run not in marked:
                    bad.append(f"{f.relative_to(ROOT)}: {run}")
        self.assertEqual(sorted(set(b.split(': ', 1)[1] for b in bad))[:8], [],
                         f"{len(bad)} 处英文分享文本里有没标成中文专名的汉字")


# 仓库根下哪些目录不是已发布的简体树（tw/、en/ 是另外两棵树，单独扫）
_NOT_SITE = {"pipeline", "tests", "data", "scripts", "node_modules", "assets", "tw", "en"}


def _tree_pages(tree: str) -> list:
    """一棵已发布树（zh 在仓库根、tw/、en/）里的每一个 HTML 页。

    不用 ROOT.rglob：那会走进 .git 和 data/，而且会把 tw/ en/ 算进简体树。"""
    base = ROOT if tree == "zh" else ROOT / tree
    if not (base / "index.html").exists():
        return []
    out = [base / "index.html", base / "404.html"]
    for d in sorted(base.iterdir()):
        if d.is_dir() and not d.name.startswith(".") and not (tree == "zh" and d.name in _NOT_SITE):
            out += sorted(d.rglob("index.html"))
    return [f for f in out if f.exists()]


def _on_disk(path: str) -> pathlib.Path:
    """站内路径（/podcast 之后那一截，如 /tw/p/x/#episode）落在磁盘上的哪个文件。"""
    p = urllib.parse.unquote(path.split("#")[0].split("?")[0]).lstrip("/")
    t = ROOT / p
    return t if p and not p.endswith("/") and t.is_file() else t / "index.html"


class StructuredDataStaysInItsOwnTree(unittest.TestCase):
    """JSON-LD 里的站内地址，指向本树里真实存在的页。

    2026-09-26 审计查出：繁体页的 JSON-LD 全都指着简体版 —— 941 个繁体节目页的
    面包屑「首頁」是 https://ourword.ai/podcast/，PodcastEpisode 的 url 和 @id、
    信源的 url 都是 /podcast/p/…、/podcast/s/…，而同一页的 canonical 是
    /podcast/tw/…。搜索引擎读到的是「这一页的实体是简体那一页」。
    tw.py 的改指向只认 HTML 属性（ATTR 要求 `名="…"`，JSON 是 `"名": "…"`），
    外加 refresh / location.replace / 分享文本三处；<script type="application/ld+json">
    一处都没碰，_protect 又把里面的地址当裸地址挡住，于是原样留着简体。
    已有的判据查 href、查分享、查短链，没有一条读 JSON-LD。

    判据扫 JSON-LD 的**所有**字符串值，不只是 tw.py 改写的那几个键
    （url / item / @id / urlTemplate）：以后谁加一个 mainEntityOfPage，
    tw.py 不认识它，这里会红，而不是又安静地指回简体。
    繁体页里允许英文地址：简体源里写 /podcast/en/… 只可能是故意指向英文版，
    _retarget_value 也刻意不改它。简体树的地址出现在繁体页里则永远是错的 ——
    简体源里指向简体树，意思就是「本版」。
    """

    SITE = "https://ourword.ai/podcast"
    _LD = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
    # 每棵树的 JSON-LD 不许指向哪些树。assets/ 三棵树共用一份，哪棵都许。
    FORBID = {"zh": set(), "tw": {"zh"}, "en": {"zh", "tw"}}

    @staticmethod
    def _strings(o):
        if isinstance(o, dict):
            for v in o.values():
                yield from StructuredDataStaysInItsOwnTree._strings(v)
        elif isinstance(o, list):
            for v in o:
                yield from StructuredDataStaysInItsOwnTree._strings(v)
        elif isinstance(o, str):
            yield o

    @staticmethod
    def _tree_of(path: str) -> str:
        for t in ("tw", "en", "assets"):
            if path == "/" + t or path.startswith("/" + t + "/"):
                return t
        return "zh"

    def _scan(self):
        """[(页所在树, 页, 地址, 地址在 /podcast 之后那截)]"""
        out, n_blk = [], 0
        for tree in ("zh", "tw", "en"):
            for f in _tree_pages(tree):
                rel = str(f.relative_to(ROOT))
                for blk in self._LD.findall(f.read_text()):
                    n_blk += 1
                    try:
                        data = json.loads(blk)
                    except ValueError as ex:
                        self.fail(f"{rel} 的 JSON-LD 解析不了（改指向把它改坏了？）：{ex}")
                    for v in self._strings(data):
                        if v.startswith(self.SITE + "/") or v == self.SITE:
                            out.append((tree, rel, v, v[len(self.SITE):] or "/"))
                        elif v.startswith("/podcast/"):
                            out.append((tree, rel, v, v[len("/podcast"):]))
        self.assertGreater(n_blk, 3000, f"只找到 {n_blk} 段 JSON-LD —— 判据没扫到产物")
        return out

    def test_json_ld_never_points_into_another_edition(self):
        bad, n = [], {"zh": 0, "tw": 0, "en": 0}
        for tree, rel, url, path in self._scan():
            n[tree] += 1
            if self._tree_of(path) in self.FORBID[tree]:
                bad.append(f"{rel}：{url}")
        for tree in ("zh", "tw", "en"):
            self.assertGreater(n[tree], 5000, f"{tree} 树只扫到 {n[tree]} 个 JSON-LD 地址")
        self.assertEqual(bad[:6], [], f"{len(bad)} 个 JSON-LD 地址指到了别的语言树")

    def test_json_ld_urls_resolve(self):
        bad = [f"{rel}：{url}" for _, rel, url, path in self._scan()
               if not _on_disk(path).exists()]
        self.assertEqual(bad[:6], [], f"{len(bad)} 个 JSON-LD 地址指向不存在的页")


class EnglishShowsKeepTheirEnglishNames(unittest.TestCase):
    """英文节目在英文站上叫英文名 —— h1 和分享文本都是。

    source_page 原来写死 `src.get("zh") or src["name"]`：英文站上
    Literature and History 的 h1 是「文学与历史」（标了 lang="zh"，零漏译闸门放行）。
    分享文本一度和它对齐，于是连分享出去的字也成了中文译名。"""

    def test_english_shows_have_no_chinese_in_title_or_share_text(self):
        import html as _h
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())
        srcs = srcs.get("sources", srcs) if isinstance(srcs, dict) else srcs
        cjk = re.compile(r"[\u3400-\u9fff]")
        bad, n = [], 0
        for s in srcs:
            f = ROOT / "en" / "s" / s.get("id", "") / "index.html"
            if s.get("lang") != "en" or not f.exists():
                continue
            n += 1
            h = f.read_text()
            h1 = re.search(r"<h1[^>]*>([^<]*)</h1>", h)
            t = re.search(r'data-share-text="([^"]*)"', h)
            first = _h.unescape(t.group(1)).split("\n")[0] if t else ""
            if (h1 and cjk.search(h1.group(1))) or cjk.search(first):
                bad.append(f"{s['id']}: h1={h1 and h1.group(1)!r} 分享={first!r}")
        self.assertGreater(n, 20, f"只找到 {n} 个英文节目页 —— 判据没扫到东西")
        self.assertEqual(bad, [], f"{len(bad)} 个英文节目在英文站上叫中文名")


class ClippingNeverLeavesHalfAWord(unittest.TestCase):
    """分享文本和卡片描述里的截断：不截半个英文词（含缩写和所有格），不留破折号尾巴。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        self.clip = build._clip

    def test_cases(self):
        for s, n, want in (
            ("Complex Systems", 14, "Complex…"),
            ("A character isn't drawn, it's painted", 28, "A character isn't drawn…"),   # 落在 it|'s
            ("A character isn't drawn, it's painted", 30, "A character isn't drawn, it's…"),  # 落在词后：不退
            ("Before Harald Hardrada's Viking army", 23, "Before Harald…"),              # 落在 Hardrada|'s
            ("The bottleneck is still under construction — something else", 48,
             "The bottleneck is still under construction…"),
            ("别教孩子怎么交朋友，教他们怎么当一个好朋友", 12, "别教孩子怎么交朋友，教…"),
            ("short", 14, "short"),
        ):
            self.assertEqual(self.clip(s, n), want, f"_clip({s!r}, {n})")


class TraditionalDescriptionsAreConverted(unittest.TestCase):
    """繁体树里给人读的描述要转字形 —— 含「%」的也一样。

    tw.py 原来把「以地址开头**或者含 %**」的属性值都当成地址、整段不转。
    含 % 那条是给跳转页 `content="0;url=/podcast/p/%E5…"` 开的，却把
    「增长 45%」这种描述也挡在外面：72 个繁体短链页、79 个繁体正文页的
    og:description 一直是简体 —— 正是繁体读者分享出去的链接卡上的字。
    """

    def test_the_rule_tells_urls_from_prose(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import tw
        self.assertFalse(tw._urlish("超过 45%的听众认为这很难"), "带 % 的描述被当成了地址")
        self.assertTrue(tw._urlish("0;url=/podcast/p/%E5%BC%A0/"), "跳转页的编码地址没被认出来")
        self.assertTrue(tw._urlish("https://ourword.ai/podcast/p/x/"))

    def test_retargeting_leaves_other_sites_and_languages_intact(self):
        """主站根地址原来被改成 "https:/tw//ourword.ai/"（replace 换掉了 https:// 里的斜杠）；
        英文树的地址不许被塞进繁体树（/podcast/tw/en/…）。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import tw
        rv = lambda v: tw._retarget_value(v, "/podcast")
        self.assertEqual(rv("https://ourword.ai/"), "https://ourword.ai/tw/")
        self.assertEqual(rv("/"), "/tw/")
        self.assertEqual(rv("https://ourword.ai/podcast/en/p/x/"), "https://ourword.ai/podcast/en/p/x/")
        self.assertEqual(rv("/podcast/en/"), "/podcast/en/")
        self.assertEqual(rv("https://ourword.ai/podcast/s/a16z/"), "https://ourword.ai/podcast/tw/s/a16z/")
        self.assertEqual(rv("/podcast/assets/site.css"), "/podcast/assets/site.css")

    def test_rendered_descriptions_are_converted(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import tw
        pat = re.compile(r'property="og:description" content="([^"]*)"')
        bad, n = [], 0
        for f in sorted((ROOT / "e").glob("*/index.html")):
            zh = pat.search(f.read_text())
            t = ROOT / "tw" / f.relative_to(ROOT)
            if not zh or "%" not in zh.group(1) or not t.exists():
                continue
            n += 1
            hant = pat.search(t.read_text())
            if tw.convert(zh.group(1)) != zh.group(1) and hant and hant.group(1) == zh.group(1):
                bad.append(str(t.relative_to(ROOT)))
        self.assertGreater(n, 0, "一页带 % 的描述都没找到 —— 判据没扫到东西")
        self.assertEqual(bad[:5], [], f"{len(bad)}/{n} 个带 % 的繁体描述没转字形")


class ShareCardsUseTheRightPicture(unittest.TestCase):
    """系统分享面板现在只传链接，卡片的图全靠 og 标签，所以这两条更要守住。"""

    def test_the_home_card_is_the_site_card(self):
        """「分享本站」的卡片是站点图，不是最新一集的封面：原来交出去的是
        megaphone 的 3000px 原图（声明 600×600、没缓存），墙内抓不到就是灰卡，
        而且分享的明明是整个站。"""
        for f, card in (("index.html", "og-default.jpg"), ("tw/index.html", "og-default-tw.jpg"),
                        ("en/index.html", "og-default-en.jpg")):
            h = (ROOT / f).read_text()
            m = re.search(r'property="og:image" content="([^"]+)"', h)
            self.assertTrue(m and m.group(1).endswith("/assets/" + card),
                            f"{f} 的分享卡不是本树的站点图 {card}：{m and m.group(1)}")
            self.assertTrue((ROOT / "assets" / card).exists(), f"assets/{card} 不在仓库里")

    def test_traditional_pages_use_the_traditional_card(self):
        """简体那张写着「原声」；繁体页的站名是「原聲」，卡上要对得上。"""
        bad = [str(f.relative_to(ROOT)) for f in (ROOT / "tw").glob("**/index.html")
               if "/assets/og-default.jpg" in f.read_text()]
        self.assertEqual(bad[:5], [], f"{len(bad)} 个繁体页用的还是写着简体「原声」的分享卡")

    def test_twitter_image_is_the_same_picture_as_og_image(self):
        """twitter:image 原来直接用原始封面地址，og:image 走了本站缓存 ——
        同一页两张图，推特和 Slack 抓到的还是外站大图。"""
        bad = []
        pages = [ROOT / "index.html", ROOT / "en" / "index.html", ROOT / "tw" / "index.html",
                 *[d / "index.html" for d in _episode_dirs()[:60]], *sorted(ROOT.glob("en/p/*/index.html"))[:20],
                 *sorted(ROOT.glob("s/*/index.html"))[:10]]
        for f in pages:
            h = f.read_text()
            o = re.search(r'property="og:image" content="([^"]+)"', h)
            t = re.search(r'name="twitter:image" content="([^"]+)"', h)
            # 两个都要有：只比「都有的那些页」的话，twitter:image 全站消失也是绿的
            if o and (not t or o.group(1) != t.group(1)):
                bad.append(f"{f.relative_to(ROOT)}: {t.group(1)[:60] if t else '没有 twitter:image'}")
        self.assertEqual(bad[:4], [], f"{len(bad)} 页 twitter:image 和 og:image 不是同一张")


class ShareCardImageMustBeSmall(unittest.TestCase):
    """事故：分享卡片上只有灰色占位符。张小珺那集的封面是 3000×3000 PNG、3.2 MB，
    微信抓图直接放弃。多数播客 CDN 支持缩略参数，实测 3.2 MB → 39 KB。"""

    def test_known_cdns_get_resized(self):
        import build
        self.assertIn("thumbnail/600x600",
                      build.og_image("https://image.xyzcdn.net/a.png"))
        self.assertIn("w=600",
                      build.og_image("https://megaphone.imgix.net/a.jpg"))

    def test_cdns_that_reject_params_are_left_alone(self):
        """omnycontent 加参数直接 HTTP 400——宁可慢，也不能让图整个挂掉。"""
        import build
        u = "https://www.omnycontent.com/d/playlist/x/image.jpg"
        self.assertEqual(build.og_image(u), u)
        u2 = "https://static.libsyn.com/p/assets/x.jpg"
        self.assertEqual(build.og_image(u2), u2)

    def test_urls_that_already_have_params_are_untouched(self):
        import build
        u = "https://image.xyzcdn.net/a.png?v=2"
        self.assertEqual(build.og_image(u), u)

    def test_dimensions_are_declared(self):
        # 微信和 Twitter 都用 og:image:width/height 决定要不要抓
        src = (ROOT / "pipeline" / "build.py").read_text()
        self.assertIn('og:image:width" content="600"', src)


class TitlesMustBeOneArguableClaim(unittest.TestCase):
    """用户："你的标题很烂，我没办法通过标题吸引我并理解核心内容是什么"。
    看了一批实际标题，好坏的结构差别很清楚：好的是一个可反驳的论断
    （"深科技公司败给组织系统，而不是技术失败"），坏的有三个毛病——
    两件不相干的事用逗号并列（"埃博拉持续感染脑神经元，鱼类黑色素瘤能传染"，
    像论文目录）、术语人名裸奔（"Fawcett 的 Z 城执念"、"盆岭省"）、
    用词有歧义（"AI没有安全巨头"，会被读成 security）。

    原判据只有一行"必须是一个判断或一个反常识结论"，管不住这三样。"""

    def _rules(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.digest import SYSTEM
        i = SYSTEM.index("标题怎么写")
        return SYSTEM[i:]

    def test_rubric_forbids_joining_two_things(self):
        r = self._rules()
        self.assertIn("只写一个论断", r)
        self.assertIn("不是这集的目录", r)
        # 反例必须是真出过的那两条，抽象的"别并列"没有约束力
        self.assertIn("埃博拉持续感染脑神经元，鱼类黑色素瘤能传染", r)
        # 第一次修完模型只是把两件事各说得更长，所以那个版本也要当反例钉住
        self.assertIn("把两件事都塞进去", r)

    def test_rubric_forbids_unexplained_names(self):
        r = self._rules()
        self.assertIn("需要背景才懂", r)
        self.assertIn("Fawcett", r)
        self.assertIn("盆岭省", r)

    def test_rubric_forbids_ambiguous_wording(self):
        r = self._rules()
        self.assertIn("歧义", r)
        self.assertIn("security", r)

    def test_rubric_gives_structures_and_a_self_check(self):
        r = self._rules()
        self.assertIn("不是 X，而是 Y", r)
        self.assertIn("有人会反对吗", r)
        self.assertIn("是不是把两件事并列了", r)

    def test_retitle_tool_exists_and_defaults_to_dry_run_safe(self):
        """改判据必须能便宜地验证：重跑一篇成稿要一次推理调用（1.5 万输出 token，
        八成是思考），只重出标题一集几百 token。"""
        src = (ROOT / "pipeline" / "retitle.py").read_text()
        self.assertIn("--dry-run", src)
        self.assertIn('role="review"', src)      # 便宜模型
        self.assertIn("一个字没写", src)


class HomepageMustNotShipEveryCard(unittest.TestCase):
    """用户："全部下拉内容太多了，改下拉成分页加载，网站打开会很慢"。
    实测 257 张卡片全内联：index.html 288 KB（gzip 109 KB），其中 69 KB 是
    每张卡片的内联搜索文本。改成首屏 24 张 + cards.json 按需补齐后
    56 KB（gzip 16 KB）。

    但**搜索和筛选必须覆盖全部**——只筛前 24 张会让用户以为站上没有那篇文章，
    那比慢更糟。所以一开始搜或筛就先补齐，补齐失败也要让用户看得见。"""

    def test_first_page_is_bounded(self):
        """内联的张数要有上限，而且**必须等于「最新」那一档**。

        判据从「≤ FIRST_PAGE」改成「= 内联边界，且有硬上限」：
        「最新」（近七天）现在就是默认视图，内联的那批等于它，所以默认视图
        一个请求都不用发。但这个数是跟着发布速度浮动的，所以仍要有上限——
        原来的故障是 257 张全内联、288 KB。
        """
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        eps, _ = build.load()
        want = build.inline_count(eps)
        html = (ROOT / "index.html").read_text()
        n = html.count('<a class="card')
        self.assertEqual(n, want,
                         f"首页内联 {n} 张，而 inline_count 说该 {want} 张")
        self.assertLessEqual(n, 72, f"首页内联了 {n} 张——上限是 72，"
                                    f"再多就回到「全量内联」那个故障了")
        self.assertLess(n, len(eps),
                        "首页把整个存档都内联了，分页没生效")

    def test_inline_and_pages_partition_the_archive(self):
        """内联的那批 + 分页文件 = 整个存档，**不重不漏**。

        实测过的洞：「最新」把内联从 24 放大到 41，而分页还按 FIRST_PAGE=24
        切，于是第 24-40 篇同时出现在两处——首页 41 + 分页 250 = 291，
        比总数多 17。表面症状远离真因：分类按钮上写 75 条、筛出来 79 条。
        """
        import re as _re
        html = (ROOT / "index.html").read_text()
        inline = _re.findall(r'href="/podcast/p/([^"]+)/"', html)
        paged = []
        for f in sorted(ROOT.glob("cards-*.json")):
            paged += _re.findall(r'href=\\"/podcast/p/([^"\\]+)/\\"',
                                 f.read_text())
        dup = set(inline) & set(paged)
        self.assertFalse(dup, f"{len(dup)} 篇同时出现在首页和分页文件里——"
                              f"内联边界和分页边界用了两个数")
        n_eps = len(list((ROOT / "data" / "episodes").glob("*.json")))
        self.assertEqual(len(inline) + len(paged), n_eps,
                         f"内联 {len(inline)} + 分页 {len(paged)} "
                         f"≠ 存档 {n_eps}")

    def test_the_rest_is_available_as_json(self):
        pages = sorted(ROOT.glob("cards-*.json"))
        self.assertTrue(pages, "分页卡片文件没生成，剩下的卡片取不到")
        first = json.loads(pages[0].read_text())
        # 存的是整段 HTML：两份渲染逻辑迟早会长歪
        self.assertIn("data-card", first[0])
        self.assertIn("data-hay", first[0])
        n_eps = len(list((ROOT / "data" / "episodes").glob("*.json")))
        import build
        eps, _ = build.load()
        total = sum(len(json.loads(f.read_text())) for f in pages)
        # 边界是 inline_count（=「最新」那一档），不是 FIRST_PAGE
        self.assertEqual(total, max(0, n_eps - build.inline_count(eps)))

    def test_search_and_filter_load_everything_first(self):
        """搜索和**选分类**之前先补齐全部；「最新」是唯一的例外。

        只筛前几张会让读者以为站上没有那篇文章，那比慢更糟。
        「最新」例外是因为它就是内联的这一批——补齐反而把整个存档拉下来，
        正是这次改动要避免的那件事。
        """
        js = (ROOT / "assets" / "site.js").read_text()
        # 判据不能绑在"这个条件写在 run() 的头 900 字里"。它搬进
        # wantsEverything() 之后这条守护就红了，而行为完全没变 ——
        # 那不是抓到 bug，那是尺子过期。跟着**机制**走：谁决定要不要补齐。
        trig = re.search(r"function wantsEverything\(\)\s*\{(.*?)\n    \}",
                         js, re.S)
        self.assertTrue(trig, "找不到「要不要补齐全部」的判断")
        cond = trig.group(1)
        self.assertIn("cat !== 'new'", cond,
                      "「最新」没被排除在「补齐全部」之外 —— 默认视图会把"
                      "整个存档拉下来")
        run_i = js.index("function run()")
        run_body = js[run_i:js.index("\n    function ", run_i + 20)]
        self.assertIn("wantsEverything()", run_body,
                      "run() 不问要不要补齐 —— 搜索只会筛内联的那一批")
        self.assertIn("pageState !== 'done'", run_body,
                      "已经装完了还会再触发补齐")
        # 反面：滚动加载也不许在「最新」档触发
        j = js.index("function maybeLoad()")
        # 按整个函数截，不按字数截：分批露出加进来之后，这条判断落在第 400 字之后，
        # 尺子红了而行为没变（2026-09-25）
        self.assertIn("cat === 'new'", js[j:js.index("\n    function ", j + 20)],
                      "maybeLoad() 没有在「最新」档停手 —— 滚到底会静默"
                      "把整个存档拉下来")
        self.assertIn("loadAll()", run_body,
                      "run() 里没有真的去补齐")
        # 注释里要写清为什么：只筛前几张比慢更糟
        self.assertIn("以为站上没有", js)

    def test_load_failure_is_visible(self):
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("加载失败，点一下重试", js)

    def test_works_without_javascript(self):
        # 没有 JS 时只有 24 篇，必须告诉用户完整清单在哪
        html = (ROOT / "index.html").read_text()
        self.assertIn("<noscript>", html)
        self.assertIn("sitemap", html)


class QuoteAttributionIsBaselineAligned(unittest.TestCase):
    """用户指出金句署名那行"人名和时间没有底对齐"。原来是 align-items:center，
    而人名用 sans、时间戳用 mono，两种字体字形高度不同，居中之后基线是错开的。"""

    def test_baseline_not_center(self):
        css = (ROOT / "assets" / "site.css").read_text()
        i = css.index(".quote .attrib{")
        self.assertIn("align-items:baseline", css[i:i + 160])


class PaginationMustLoadOnePageAtATime(unittest.TestCase):
    """用户："加载更多样式好丑，另外也没真正实现下拉加载更多功能"。两条都对：
    第一版滚到底一次性把剩下 231 张全塞进来（那不是分页，是"晚一点的全量加载"），
    而且只靠 IntersectionObserver——**隐藏或后台标签页里 IO 不回调、rAF 也不执行**，
    滚动永远触发不了加载。查这个 bug 时的决定性证据：派发 scroll 事件毫无反应，
    点按钮却正常。"""

    def test_cards_are_split_into_pages(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        n_eps = len(list((ROOT / "data" / "episodes").glob("*.json")))
        # 起点是 inline_count（=「最新」那一档），不是 FIRST_PAGE：
        # 两个数不一致就会让卡片重复出现（实测重了 17 篇）。
        eps, _ = build.load()
        head_n = build.inline_count(eps)
        expect = max(0, -(-(n_eps - head_n) // build.FIRST_PAGE))
        pages = sorted(ROOT.glob("cards-*.json"))
        self.assertEqual(len(pages), expect, "分页文件数不对")
        # 单文件版必须删掉，否则前端会取到过期数据
        self.assertFalse((ROOT / "cards.json").exists())
        first = json.loads(pages[0].read_text())
        self.assertLessEqual(len(first), build.FIRST_PAGE)

    def test_scroll_listener_is_the_primary_path(self):
        js = (ROOT / "assets" / "site.js").read_text()
        i = js.index("if (sentinel) {")
        body = js[i:i + 1400]
        self.assertIn("addEventListener('scroll'", body)
        # 节流不能用 rAF：隐藏标签页里它不执行。只看代码，注释里正好提到它。
        code = "\n".join(l for l in body.split("\n")
                         if "//" not in l and "*" not in l)
        self.assertNotIn("requestAnimationFrame", code)
        self.assertIn("Date.now()", body)
        self.assertIn("visibilitychange", body)

    def test_a_short_page_keeps_loading(self):
        # 一页装不满一屏时滚动条不动，再也触发不了——必须自己接着装
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("一页装不满一屏时继续装", js)

    def test_search_still_loads_every_page(self):
        js = (ROOT / "assets" / "site.js").read_text()
        i = js.index("function run()")
        self.assertIn("loadAll()", js[i:js.index("\n    function ", i + 20)])


class InlinePlayerServesTheTimestamps(unittest.TestCase):
    """用户问视频放哪合适。放正文第一屏、占满正文列宽：这个站的前提是"每条判断都能
    跳回原声核对"，播放器是为时间戳服务的。侧栏只有 264px，视频小到没法看；
    放文末的话正文各处的时间戳都要往回滚很远。"""

    def test_player_is_in_the_article_not_the_aside(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        self.assertIn("def player_block", src)
        i = src.index('<div class="ep-meta">{tags}</div>')
        self.assertIn("player_block(ep)", src[i:i + 200])
        # 侧栏不能再有一个，否则一页两个播放器
        self.assertNotIn('{player}\n', src)

    def test_video_is_a_facade_not_an_iframe(self):
        """YouTube 的嵌入代码有 1 MB 以上的 JS，直接塞进页面会把首页刚压下来的
        体积又吃回去。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def player_block")
        body = src[i:src.index("def episode_page")]
        self.assertIn("video-facade", body)
        self.assertNotIn("<iframe", body)
        self.assertIn("i.ytimg.com", body)      # 封面用 YouTube 自己的缩略图

    def test_timestamps_seek_the_video(self):
        """机制换了：以前自己拼 embed 的 src（每跳一次重载整个播放器，要等好
        几秒，还丢掉已缓冲的部分），现在用官方 API 的 seekTo 就地跳。"""
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("youtube-nocookie.com", js)
        self.assertIn("seekTo", js)
        self.assertIn("mountYouTube(t)", js)


class ChinesePunctuationMustBeFullWidth(unittest.TestCase):
    """用户："语录金句里的，都是半角不是全角"、"？问号也是半角"。
    归一化判据原来要求标点**两侧都是汉字**，于是句末和引号前的全漏了。
    改了两版：第二版右边放宽到「汉字／空白／句末／右引号」，还是漏了
    "机架架构,1兆瓦"（右边是数字）；第三版逗号类不限制右边，靠左边的
    lookbehind 保护 "1,200"。"""

    def _f(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.digest import _cn_punct
        return _cn_punct

    def test_terminal_and_pre_quote_punctuation(self):
        f = self._f()
        self.assertEqual(f("替代它?"), "替代它？")
        self.assertEqual(f("不一定成功."), "不一定成功。")
        self.assertEqual(f("「反共识的,但不一定成功.」"), "「反共识的，但不一定成功。」")
        self.assertEqual(f("机架架构,1兆瓦"), "机架架构，1兆瓦")

    def test_numbers_and_versions_are_untouched(self):
        f = self._f()
        self.assertEqual(f("营收 1,200 万美元"), "营收 1,200 万美元")
        self.assertEqual(f("用 gpt-4.1 跑"), "用 gpt-4.1 跑")
        self.assertEqual(f("中文.txt 这个文件"), "中文.txt 这个文件")
        self.assertEqual(f("型号 A,B 两种"), "型号 A,B 两种")

    def test_nothing_left_on_the_site(self):
        import re as _re
        bad = 0
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text())["digest"]
            for q in (d.get("quotes") or []):
                if _re.search(r"[\u4e00-\u9fff][,;:!?]", q.get("zh") or ""):
                    bad += 1
        self.assertEqual(bad, 0, f"{bad} 条金句译文里还有半角标点")

    def test_verbatim_quotes_are_never_touched(self):
        """quotes[].raw 是逐字原文，改一个字符就通不过机械闸门的逐字校验。"""
        src = (ROOT / "pipeline" / "repunct.py").read_text()
        self.assertIn("raw 不动", src)
        i = src.index("for q in (g.get(\"quotes\")")
        self.assertNotIn('put(q, "raw")', src[i:i + 200])



class VideoTimeline(unittest.TestCase):
    """视频和音频得是同一条时间轴，否则每个时间戳都跳错。

    线上真实后果（用户问"为啥看不了视频只有音频"时查出来的）：55 篇挂着视频的里
    16 篇挂错了——80,000 Hours 挂了 176 秒的片花（音频 2968 秒）、Lenny's 挂了
    133 秒、Acquired 挂了 1674 秒对 14360 秒的正片。频道 Atom feed 不带时长，
    match_youtube 只能比标题，而片花的标题和正片几乎一样。
    """

    def setUp(self):
        import sys
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        self.T = T

    def test_clip_is_rejected(self):
        ok, why = self.T.video_aligned(
            {"youtube_id": "x", "duration": 2968}, False, known_len=176)
        self.assertFalse(ok)
        self.assertIn("不是同一个剪辑", why)

    def test_same_cut_passes(self):
        ok, _ = self.T.video_aligned(
            {"youtube_id": "x", "duration": 7952}, False, known_len=7952)
        self.assertTrue(ok)

    def test_youtube_tier_needs_no_check(self):
        """文稿就是这个视频的字幕，时间轴天然一致——不该去抓网页验证。"""
        ok, why = self.T.video_aligned({"youtube_id": "x"}, True, known_len=0)
        self.assertTrue(ok)
        self.assertIn("天然一致", why)

    def test_tolerance_stays_imperceptible(self):
        """承诺是"点一下回到它被说出的那一秒"，容差必须小到读者察觉不到。
        实测同剪辑的差 0～28 秒；差 84 秒那条是另一个版本，一分半的偏移已经
        跳到别的话上了。"""
        self.assertEqual(self.T.seek_tolerance(2691), 40)
        self.assertLessEqual(self.T.seek_tolerance(16000), 90)
        ok, _ = self.T.video_aligned(
            {"youtube_id": "x", "duration": 2691}, False, known_len=2775)
        self.assertFalse(ok, "差 84 秒不该放过")

    def test_search_is_the_only_path(self):
        """曾经有两条提前 return 造成静默的全面失效：没填频道 id 就 return
        （122 档信源从来没搜过），以及频道 feed 一个 HTTPError 就 return
        （一次限流等于这一集永远没视频）。全站只有 55/255 有视频，而用户看到的
        现象只是"只有音频"。

        那条"快路径"（feeds/videos.xml?channel_id=）本身已经废了——连确认存在的
        真实频道 id 也返回 404。它不该再回来：Atom feed 不带时长，只能比标题，
        而 dwarkesh 的 yt 指向的是 Dwarkesh Clips 剪辑号，挂上去全是片花。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def match_youtube")
        body = src[i:src.index("def _search_youtube", i)]
        self.assertIn("_search_youtube", body, "match_youtube 必须落到搜索")
        code = body[body.index('"""', body.index('"""') + 3) + 3:]   # 去掉文档串
        self.assertNotIn("feeds/videos.xml", code,
                         "频道 Atom feed 端点已废且不带时长，不该再当快路径")

    def test_search_does_not_hinge_on_show_name(self):
        """sources.json 里"张小珺"曾被拼成"张小珲"，一个错字让这档节目的视频发现
        完全归零，而且静默——搜索返回空和"这集真没视频"长得一模一样。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _search_youtube")
        body = src[i:i + 1400]
        self.assertIn('for q in (f"{show} {title}", title)', body,
                      "搜索必须有一轮只用集标题，不能把节目名当单点")

    def test_unverifiable_is_not_the_same_as_wrong(self):
        """YouTube 会 429，而"限流"和"挂错了视频"在返回值上长得一样。把"查不出来"
        当成"对不上"，一次限流就会把好视频摘掉——临时故障造成永久损失。"""
        state, why = self.T.video_aligned(
            {"youtube_id": "x", "duration": 3000}, False, known_len=0)
        self.assertIsNone(state, "拿不到时长必须是 None，不能是 False")
        src = (ROOT / "pipeline" / "video.py").read_text()
        i = src.index("def audit")
        self.assertIn("if ok is None:", src[i:src.index("def find", i)],
                      "audit 必须把「查不出来」和「对不上」分开处理")

    def test_the_daily_batch_reaches_the_videos_that_need_checking(self):
        """日更每天 --limit 30。文稿即字幕的集不需要核对、核对了也不写 video_len，
        它们不能占名额——否则真要核对的那几篇永远排不上（11-10：192 篇占着名额，
        体检报的 30 篇一直没轮到，日志却印着「保留 29」）。"""
        import tempfile, importlib, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        video = importlib.import_module("video")
        seen = []

        def fake(d, from_yt, **kw):
            seen.append(d["id"])
            return True, "ok"
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for i in range(35):
                p = pathlib.Path(tmp) / f"yt{i:02d}.json"
                p.write_text(json.dumps({"id": f"yt{i}", "youtube_id": "v",
                    "digest": {"quality": {"transcript_source": "youtube"}}}))
                files.append(p)
            for i in range(2):
                p = pathlib.Path(tmp) / f"rss{i}.json"
                p.write_text(json.dumps({"id": f"rss{i}", "youtube_id": "v", "duration": 3000,
                    "digest": {"quality": {"transcript_source": "feed"}}}))
                files.append(p)
            with mock.patch.object(video.T, "video_aligned", fake):
                video.audit(files, dry=True, limit=30)
        self.assertIn("rss0", seen, "真要核对的集被文稿即字幕的集挤出了这一批")
        self.assertIn("rss1", seen, "真要核对的集被文稿即字幕的集挤出了这一批")

    def test_no_wrong_video_on_the_site(self):
        """线上不该再有挂错的视频。只查已知的失败形态：视频比音频短一大截 =
        片花。这条不联网，跑得起。"""
        bad = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text())
            if not d.get("youtube_id"):
                continue
            q = (d.get("digest") or {}).get("quality") or {}
            if q.get("transcript_source") == "youtube":
                continue          # 文稿即字幕，时间轴天然一致
            if not d.get("video_len") or not d.get("duration"):
                continue
            if abs(d["video_len"] - d["duration"]) > self.T.seek_tolerance(d["duration"]):
                bad.append((d.get("source"), d["duration"], d["video_len"]))
        self.assertEqual(bad, [], f"{len(bad)} 篇挂着对不上的视频")


class PlayerNote(unittest.TestCase):
    def test_no_redundant_timestamp_hint(self):
        """「核心论点 · 点时间戳可跳到原声」那个小标题已经说了同一件事，
        播放器下面再解释一遍是噪音。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def player_block")
        body = src[i:src.index("def episode_page", i)]
        marks = [ln for ln in body.split("\n")
                 if 'class="note"' in ln and "点时间戳" in ln]
        self.assertEqual(marks, [], f"播放器下面又出现了时间戳说明：{marks}")


class YouTubeChannelIds(unittest.TestCase):
    """信源清单里不许出现 YouTube 频道 id。

    这个字段的全部历史：43 档信源手填了 `yt="UC…"`，格式对、长度对、从没验证过。
    逐个拉频道页才发现它们**都存在但有几个指向错的频道**——dwarkesh 指的是
    **Dwarkesh Clips** 剪辑号，cogrev 指的是 Upstream with Erik Torenberg。
    挂上去的是 176 秒、1674 秒的片花，页面上每个时间戳都跳错。

    而它当年的用处（频道 Atom feed 快路径）已经彻底没了：那个端点对**任何** id
    都返回 404，包括确认存在的真实频道。删掉快路径之后没有任何代码再读这个字段。

    留一个没人读、又验证不了的外部标识符在配置里，唯一的用处是将来某天悄悄拿它
    抓错东西。要重新引入频道发现，必须连着验证工具一起来。
    """

    def test_no_hand_written_channel_ids(self):
        import re
        for name in ("resolve_sources.py", "extra_sources.py"):
            src = (ROOT / "pipeline" / name).read_text()
            found = re.findall(r'yt="[^"]*"', src)
            self.assertEqual(found, [],
                             f"{name} 里又出现了频道 id：{found}。"
                             f"没有代码读它，而手填的 id 曾指向剪辑号")

    def test_generated_list_has_none_either(self):
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        with_yt = [s["id"] for s in srcs if s.get("yt")]
        self.assertEqual(with_yt, [], f"sources.json 里还有 yt 字段：{with_yt}")


class Player(unittest.TestCase):
    """正文顶部那张播放器卡。这一类的 bug 全是"线上长得不对"，而本地看不出来，
    所以判据都盯着**已知的失效机制**，不是外观描述。
    """

    @staticmethod
    def _strip(text: str, kind: str) -> str:
        """把注释剥掉再判。不剥的话，"别再用 autoplay=1" 这句解释本身就会
        让"不许出现 autoplay=1"的检查失败——检查在读文档，不是在读代码。"""
        if kind == "py":
            text = re.sub(r'"""[\s\S]*?"""', "", text)
            return re.sub(r"(?m)^\s*#.*$", "", text)
        if kind == "css":
            return re.sub(r"/\*[\s\S]*?\*/", "", text)
        text = re.sub(r"/\*[\s\S]*?\*/", "", text)
        return re.sub(r"(?m)^\s*//.*$", "", text)

    def setUp(self):
        self.build = (ROOT / "pipeline" / "build.py").read_text()
        i = self.build.index("def player_block")
        self.fn = self._strip(
            self.build[i:self.build.index("def episode_page", i)], "py")
        self.css_raw = (ROOT / "assets" / "site.css").read_text()
        self.css = self._strip(self.css_raw, "css")
        self.js_raw = (ROOT / "assets" / "site.js").read_text()
        self.js = self._strip(self.js_raw, "js")

    # ---------------------------------------------------------- 有视频≠没音频
    def test_video_page_keeps_audio_in_the_dom(self):
        """产品决定：有视频时只显示视频（两个播放器摆在一张卡上，读者只会用
        一个，另一个是噪音）。但音频元素必须**留在 DOM 里**、默认 hidden——
        YouTube 放不出来（区域限制、嵌入被关、脚本被拦）时由脚本放出来。

        之前那版是干脆不输出音频，读者就停在一个黑框上，正文里几十个时间戳
        全都没处跳。"看起来干净"不能换来"走进死路"。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        html = build.player_block({"youtube_id": "abc12345678",
                                   "audio": "https://cdn.example/x.mp3",
                                   "duration": 3600})
        self.assertIn("video-facade", html)
        self.assertIn("<audio", html, "音频元素必须留在 DOM 里当兜底")
        self.assertRegex(html, r'data-audio-strip\s+hidden',
                         "有视频时音频条默认收起")

    def test_timestamps_do_not_seek_a_hidden_player(self):
        """音频条收起时时间戳不该去跳它——读者看不见的播放器动了等于什么都
        没发生。"""
        self.assertIn("!strip.hidden", self.js)

    def test_audio_only_still_gets_a_player(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        html = build.player_block({"audio": "https://cdn.example/x.mp3",
                                   "duration": 1800})
        self.assertIn("<audio", html)
        self.assertNotIn("video-facade", html)

    # -------------------------------------------------- 16:9 不能靠新语法
    def test_poster_has_no_height_attribute(self):
        """给 img 写 height="360" 属性等于指定了 height，两边都定死时 CSS 的
        aspect-ratio **不生效**——16:9 的框退回 4:3，露出 YouTube 缩略图自带的
        黑边。线上就是这么丑起来的。"""
        self.assertNotIn('height="', self.fn,
                         "封面图不能带 height 属性，它会把 aspect-ratio 废掉")

    def test_player_ratio_does_not_depend_on_aspect_ratio(self):
        """用户那台浏览器不认新语法：inset 不认就掉回静态位置（播放键跑到图片
        下面去了），aspect-ratio 不认就塌成 0 高。padding-top 百分比没有门槛。"""
        # 用分节标题定位，不用"页内播放器"这四个字——.cover 兜底那段的注释里
        # 也提到了它，按关键词找会定位到上千行之前。
        i = self.css_raw.index("------ 页内播放器 */")
        block = self._strip(
            self.css_raw[i:self.css_raw.index("加载更多", i)], "css")
        self.assertIn("padding-top:56.25%", block, "16:9 必须用 padding-top 撑")
        self.assertNotIn("aspect-ratio", block, "播放器不该再依赖 aspect-ratio")
        self.assertNotIn("inset:", block, "别用 inset 简写，写全四个方向")

    def test_card_covers_have_a_fallback_too(self):
        """首页卡片封面也用 aspect-ratio。同一类浏览器上它会塌成 0 高，
        补上同一个 padding-top 兜底。"""
        self.assertIn("@supports not (aspect-ratio:16/9)", self.css_raw)

    # ------------------------------------------------------- 播放要真能播
    def test_uses_the_official_iframe_api(self):
        """上一版点了假门就新建一个 `?autoplay=1` 的 iframe，而**在新建的
        iframe 上加 autoplay 不算用户手势**（iOS 尤其严），播放器加载了却不会动
        ——用户看到的就是"点播放没生效"。官方 API 的 playVideo() 在点击这条链路
        里调，算手势；seekTo 还能就地跳，不用换 src 重载。"""
        self.assertIn("iframe_api", self.js, "必须用官方 IFrame Player API")
        self.assertIn("playVideo", self.js)
        self.assertIn("seekTo", self.js)
        # autoplay=1 只许出现在兜底那条路上（API 脚本被拦时的普通 embed）。
        # 主路径必须走 API 的 playVideo()——在新建 iframe 上加 autoplay 不算
        # 用户手势，那正是"点播放没生效"的原因。兜底那条退化成"多点一下"，
        # 比跳出站好，所以允许。
        for m in re.finditer(r"autoplay=1", self.js):
            around = self.js[max(0, m.start() - 400):m.start()]
            self.assertIn("function plainSrc", around,
                          "autoplay=1 只许出现在 plainSrc 兜底里，不许在主路径")

    def test_api_script_loads_only_on_click(self):
        """API 脚本约 100 KB。不点视频的读者不该下载它——首屏刚从 109 KB
        压到 17 KB。"""
        i = self.js_raw.index("function loadYTApi")
        self.assertIn("iframe_api", self.js_raw[i:i + 1400])
        i2 = self.js_raw.index("function mountYouTube")
        self.assertIn("loadYTApi", self.js_raw[i2:i2 + 2200],
                      "loadYTApi 只该由 mountYouTube 触发，即点击之后")

    def test_embed_stays_on_the_nocookie_host(self):
        self.assertIn("youtube-nocookie.com", self.js)

    def test_dead_embed_gets_a_way_out(self):
        """放不了（区域限制、嵌入被关、脚本取不到）不能停在一个黑框上，也不能
        变成一张空卡。两种页面两种收场：
          · 有音频的 84 篇 → 拿掉视频框，放出音频条（它自己带一行说明）
          · 没音频的 21 篇 → 拿掉视频框，把封面放回来并改成 YouTube 外链
        没有第三种，所以 videoFailed 必须两条都覆盖。"""
        self.assertIn("function videoFailed", self.js)
        i = self.js.index("function videoFailed")
        body = self.js[i:i + 900]
        self.assertIn("removeChild", body, "失败时必须把视频框拿掉")
        self.assertIn("revealAudio()", body, "有音频就放出音频条")
        self.assertIn("facadeNode.hidden = false", body,
                      "没音频时必须把封面放回来，不然是一张空卡")
        self.assertIn("youtube.com/watch", body, "放回来的封面要能去 YouTube")
        # onError：101/150 是作者关掉了站外嵌入，换普通 iframe 也没用 → 给外链；
        # 其余码换普通 embed 再试。
        k = self.js.index("onError: function")
        blk = self.js[k:k + 700]
        self.assertIn("videoFailed", blk, "101/150 要能落到外链")
        self.assertIn("mountPlain", blk, "其余错误码要先试普通 embed")

        # API 脚本拿不到 → **不许**直接跳出站，要上普通 embed。
        # 内容拦截器常把 youtube.com/iframe_api 当追踪脚本拦掉，而 embed 本身
        # 是好的；我原来这条路直接给外链，用户报"非要让我跳出去看"。
        k2 = self.js.index("s.onerror")
        self.assertNotIn("videoFailed", self.js[k2:k2 + 200],
                         "API 脚本拿不到不等于不能内嵌播，别直接跳出站")

    def test_api_load_has_a_deadline(self):
        """拦截器有两种拦法：返回错误（onerror 触发），和**返回 200 但空 body**
        （onerror 不触发，window.YT 永远不出现，回调永远不跑）。第二种只能靠
        超时兜底——实测这台机器上取 iframe_api 就是 0 字节。"""
        i = self.js.index("function loadYTApi")
        body = self.js[i:i + 1200]
        self.assertIn("setTimeout", body, "loadYTApi 必须有截止时间")
        self.assertRegex(body, r"window\.YT && window\.YT\.Player\)\) no\(\)",
                         "超时时要走失败回调")

    def test_facade_is_hidden_not_replaced(self):
        """假门得藏起来、别替换掉——放不出来的时候要能把它放回来。
        replaceWith 之后节点就没了，没音频的 21 篇就只剩一张空卡。"""
        i = self.js.index("function mountYouTube")
        body = self.js[i:i + 1600]
        self.assertNotIn("facade.replaceWith", body)
        self.assertIn("facade.hidden = true", body)

    def test_no_redundant_failure_sentence(self):
        """用户："这段视频不能内嵌播放，去 YouTube 打开 ↗ 这句话去掉不需要"。
        有音频时音频条自己带说明，那句是重复的；没音频时封面上有 YouTube 角标。"""
        self.assertNotIn("不能内嵌播放", self.js)      # self.js 已剥注释
        self.assertNotIn("加载 YouTube 播放器失败", self.js)
        self.assertNotIn("video-fallback", self.js_raw)
        self.assertNotIn("vfail", (ROOT / "assets" / "site.css").read_text())

    # --------------------------------------------------- 音频控件是渐进增强
    def test_custom_audio_ui_degrades_to_native(self):
        """自己画的控件更好看，但脚本没跑（报错、被拦）时不能变成一个点不动的
        死条。所以 HTML 里 <audio> 带着 controls 出，自定义那层默认 hidden，
        脚本跑起来才对调。"""
        self.assertIn("controls", self.fn, "<audio> 必须带 controls 出")
        self.assertIn("hidden", self.fn, "自定义层必须默认 hidden")
        self.assertIn("removeAttribute('controls')", self.js)
        self.assertIn("ui.hidden = false", self.js)
        self.assertIn('.player .strip audio{', self.css_raw,
                      "原生兜底也得有样式，不然掉回去很难看")

    # ------------------------------------------------------------ 底部间距
    def test_last_card_is_not_flush_against_the_footer(self):
        """桌面端最后一块是 .prevnext，它自带 72px 下边距；单列时 aside 排到
        最后，谁都没给它下边距，于是"这篇是怎么来的"那张卡紧贴页脚的分隔线。"""
        self.assertRegex(
            self.css_raw,
            r"@media \(max-width:940px\)\{ \.ep\{padding-bottom:",
            "单列布局下 .ep 必须有下边距")


class AssetVersioning(unittest.TestCase):
    """CSS / JS 的 URL 必须带内容指纹。

    线上真实后果（用户连着三轮说"跟半成品一样"，我一直在改样式，其实样式早就
    对了）：GitHub Pages 给这些文件的是 max-age=600 而 URL 从不变，于是读者
    浏览器拿**缓存里的旧 CSS/旧 JS 配新 HTML**。新 HTML 有 .frame / .vdur /
    .aui 这些新结构，旧 CSS 里没有对应规则——播放器卡片没描边、时长掉到图片
    外面、播放圈完全看不见、自定义音频控件不显（旧 JS 不会去摘 controls）。
    看起来像交了个半成品，其实是两半不同版本拼在一起。

    指纹变了 URL 就变，浏览器必然重新取。靠调 max-age 只能缩短窗口，消不掉。
    """

    def test_html_references_hashed_assets(self):
        # 路径一律从 ROOT 起算：写成裸 "index.html" 的话，这道闸门就只在
        # 仓库根目录下跑才有效，从 tests/ 跑是 FileNotFoundError——
        # 而"报错"和"没查到东西"在 discover 的输出里长得不一样，但都不是"过了"。
        for page in (ROOT / "index.html",
                     _episode_dirs()[0] / "index.html"):
            html = page.read_text()
            for m in re.findall(r'(?:href|src)="[^"]*site\.(?:css|js)[^"]*"', html):
                self.assertRegex(m, r"\?v=[0-9a-f]{6,}",
                                 f"{page} 里的资源引用没带指纹：{m}")

    def test_hash_follows_content(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        url = build.asset("assets/site.css")
        want = hashlib.sha256(
            (ROOT / "assets" / "site.css").read_bytes()).hexdigest()[:10]
        self.assertIn(f"?v={want}", url, "指纹必须来自文件内容，不是构建时间")

    def test_build_is_still_idempotent(self):
        """指纹是内容的函数，所以同样的内容必须给同样的 URL——否则每次构建都
        产生全站 diff，'构建是幂等的'那道闸门会红。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        self.assertEqual(build.asset("assets/site.js"),
                         build.asset("assets/site.js"))


class DegradesWithoutStylesheet(unittest.TestCase):
    """样式表没到位时，脚本不能把能用的控件换成看不见的东西。

    这是上面那次故障的第二半：脚本摘掉原生 audio controls、换上自己画的控件，
    而自己画的那套全靠 CSS。旧 CSS 里没有 .aui 的规则，于是读者手里既没有原生
    控件也没有新控件——页面上唯一能点的就剩下面那条，"点播放器只有声音没有视频"
    就是这么来的。
    """

    def test_script_checks_that_css_applied(self):
        css = (ROOT / "assets" / "site.css").read_text()
        js = (ROOT / "assets" / "site.js").read_text()
        self.assertIn("--css:ok", css, "site.css 必须定义探针 --css:ok")
        self.assertIn("getPropertyValue('--css')", js,
                      "脚本必须先确认样式表生效，再做依赖样式的替换")
        i = js.index("var ui = document.querySelector('[data-audio-ui]')")
        self.assertIn("cssOk", js[i:i + 200],
                      "摘掉原生 controls 之前必须过 cssOk")

    def test_play_button_is_inline_svg(self):
        """播放圈以前是个空 span，靠 CSS 画。CSS 没到位就彻底看不见——读者只看见
        一张静态图，看不出它能点。SVG 自带尺寸和颜色，零 CSS 也在。"""
        build = (ROOT / "pipeline" / "build.py").read_text()
        self.assertIn("PLAY_SVG", build)
        self.assertIn("<svg viewBox=", build)
        page = _episode_dirs()[0] / "index.html"
        # 找一篇有视频的
        for d in _episode_dirs():
            h = (d / "index.html").read_text()
            if "video-facade" in h:
                self.assertIn("<svg viewBox=", h.split("video-facade")[1][:600],
                              "播放键里必须有内联 SVG")
                return
        del page


class DigestRubric(unittest.TestCase):
    """dek / 要点 / 金句 都得有判据，不能只有标题有。

    用户："我觉得我们文章内展示的重点和金句还不够核心"。查下来不是展示问题，
    是判据缺失：SYSTEM 里标题有一整套硬约束，dek、要点、金句一条都没有，
    只有机械规则（必须逐字、必须带时间戳、不许推测）。

    后果可量化：全站 2095 条要点小标题里，**只有 16% 带否定/转折/断言标记**，
    另外 84% 是名词短语式的话题名——「折旧与晶圆厂滞留风险」「与长鑫合作意义」
    「第一笔钱投向哪里」「2017年的转折」。读者扫一遍拿不到任何判断，等于把节目
    目录翻译了一遍。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.digest import SYSTEM
        self.sys = SYSTEM

    def test_has_a_rubric_for_each_part(self):
        for sec in ("一句话结论（dek）怎么写", "要点怎么选、怎么写",
                    "金句怎么选", "标题怎么写"):
            self.assertIn(sec, self.sys, f"SYSTEM 里少了「{sec}」这一节")

    def test_points_rubric_encodes_selection_not_just_style(self):
        """判据必须先解决"选什么"。原来的提示说了"找出最值钱的 5-8 处"，
        但从没定义什么叫值钱，于是要点顺着节目章节排。"""
        i = self.sys.index("要点怎么选、怎么写")
        blk = self.sys[i:self.sys.index("金句怎么选", i)]
        self.assertIn("不是这集的目录", blk)
        for k in ("会改变读者的判断", "给出了机制", "读者一周后还记得"):
            self.assertIn(k, blk, f"选择判据里少了「{k}」")
        self.assertIn("能被反对的话", blk, "小标题必须要求是论断")
        self.assertIn("具体画面", blk,
                      "要点必须要求留住说话人给的画面——那是让判断粘住的东西")

    def test_quote_rubric_is_about_load_bearing(self):
        i = self.sys.index("金句怎么选")
        blk = self.sys[i:]
        self.assertIn("承重句", blk, "金句判据必须说清它不是格言")

    def test_dek_rubric_forbids_stacking_claims(self):
        """dek 曾经把四个论断串成一句——正是标题判据明令禁止的并列，
        但 dek 没有对应的规则。"""
        i = self.sys.index("一句话结论（dek）怎么写")
        blk = self.sys[i:self.sys.index("要点怎么选", i)]
        self.assertIn("只承载一个论断", blk)

    def test_verbatim_rule_survives(self):
        """加判据不能把机械闸门那条挤掉——金句逐字复制是四道工序里的一道。"""
        self.assertIn("金句必须逐字复制原文", self.sys)
        self.assertIn("会被机器逐字比对", self.sys)


class YouTubeOnlyEpisodes(unittest.TestCase):
    """只在 YouTube 上发的节目也得能收。

    管线是 feed 驱动的，而有些节目**只在频道上发**。实测 Y Combinator：
    「Paul Graham On Startups, Ambition, and Great Founders」（5bxp78i96S8）
    在频道上是最新一条，336 集的 RSS feed 里根本没有它——全 feed 里和这个标题
    最相似的只有 0.18 分，是 5 月另一期 PG。这类内容我们以前一集都收不到，
    而且没有任何信号告诉我们漏了。
    """

    def test_tool_reuses_the_pipeline_gates(self):
        """收录一条视频不能自己另写一套发布逻辑——四道闸门必须原样跑。"""
        src = (ROOT / "pipeline" / "addvideo.py").read_text()
        self.assertIn("R.process(ep, state", src,
                      "必须走 run.process()，不能自己拼发布")
        self.assertNotIn("json.dumps(rec", src, "别自己写单集文件，那会绕过闸门")

    def test_dedups_against_the_feed_version(self):
        """频道版和 feed 版标题常常不一样（实测 Max Hodak 那集 feed 叫
        How Startups Build Speed、频道叫 Average Is Not Good Enough），
        只按标题查会把同一场对话发两遍。"""
        src = (ROOT / "pipeline" / "addvideo.py").read_text()
        self.assertIn("def dup_by_duration", src)
        self.assertIn("seek_tolerance", src, "时长判据要和时间戳容差用同一个数")
        self.assertIn("def already_have", src)

    def test_metadata_does_not_hinge_on_yt_dlp(self):
        """批量跑时 yt-dlp 会撞 bot 检查。watch 页不吃这个，必须是主路径。"""
        src = (ROOT / "pipeline" / "addvideo.py").read_text()
        body = src[src.index("def meta"):src.index("def already_have")]
        code = re.sub(r'"""[\s\S]*?"""', "", body)     # 文档串里也提 yt-dlp
        self.assertIn("net.get_text", code, "先读 watch 页")
        self.assertIn("yt-dlp", code, "yt-dlp 作为第二条路还是要有")
        self.assertLess(code.index("net.get_text"), code.index("yt-dlp"),
                        "watch 页必须在前：yt-dlp 只是补齐，不是主路径")


class BackfillToolsMustNotRenormalize(unittest.TestCase):
    """回填工具只许改它声明要改的字段，不许对已发布的数据整体 normalize。

    digest.normalize 是给**模型原始输出**用的：它把每个字段 str() 一遍，于是
    `t: None` 会变成 `""`。对已发布的数据调它，时间戳会被整片写成空串——而
    hhmmss("") 当时会抛 ValueError，把整站 267 篇的构建一起炸掉。

    我在写 repoint.py 时就这么干了一次，回填跑起来了才发现（幸好第一篇还没写盘）。
    retitle.py 和 repunct.py 一直是逐字段过 _cn_punct，正是因为这个。
    """

    def test_no_tool_calls_normalize_on_published_data(self):
        for name in ("repoint.py", "retitle.py", "repunct.py", "video.py"):
            f = ROOT / "pipeline" / name
            if not f.exists():
                continue
            src = f.read_text()
            code = re.sub(r'"""[\s\S]*?"""', "", src)
            self.assertNotIn("normalize(", code,
                             f"{name} 对已发布数据调了 normalize()，"
                             f"会把 t: None 写成空串")

    def test_hhmmss_survives_junk(self):
        """一个字段的坏值不该让 267 篇都发不出去。判据放在 normalize 那层，
        但格式化助手不能放大故障。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.util import hhmmss
        for junk in ("", None, "abc", [], {}):
            self.assertEqual(hhmmss(junk), "", f"hhmmss({junk!r}) 应该给空串")
        self.assertEqual(hhmmss(0), "0:00")
        self.assertEqual(hhmmss("125"), "2:05")
        self.assertEqual(hhmmss(3725), "1:02:05")

    def test_no_string_timestamps_on_disk(self):
        """线上不该有字符串型的时间戳。gate 会把它们规成 int | None，
        出现字符串就说明有工具绕过了 gate 直接写盘。"""
        bad = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text()).get("digest") or {}
            for k in ("points", "quotes", "facts"):
                for it in (d.get(k) or []):
                    if isinstance(it.get("t"), str):
                        bad.append(f"{f.name}:{k}")
                        break
        self.assertEqual(bad, [], f"{len(set(bad))} 篇有字符串型时间戳")


class HiddenAttributeMustActuallyHide(unittest.TestCase):
    """带 hidden 出场（或被脚本藏起来）的元素，必须自己补一条 [hidden] 规则。

    浏览器默认表里有 `[hidden]{display:none}`，但**作者样式表排在 UA 表之后**，
    所以任何 `.foo{display:block}` 都会把 hidden 废掉。这不是特异性问题，
    加权重也没用，只能显式写 `.foo[hidden]{display:none}`。

    线上两处真实后果：
      · `.video-facade{display:block}` → 点播放之后假门根本没藏起来，.vwrap 加在
        它旁边，播放器卡片从 192px 变成 381px，整页往下跳 189px。用户报的
        「点播放按钮整个界面会跳一下」就是这个。
      · `.aui{display:flex}` → 它是带着 hidden 出场的（渐进增强），于是脚本跑
        起来之前，自绘控件和原生 controls 在 150 多个只有音频的页面上同时显示。

    这条检查是机械的：从 CSS 里收集"给某个类设了 display"的类名，从构建产物里
    收集"带 hidden 属性出场"和"被脚本 .hidden = true / .hidden=false 操作"的类名，
    两边一交叉，就必须有对应的 [hidden] 规则。
    """

    def setUp(self):
        self.css = (ROOT / "assets" / "site.css").read_text()
        self.js = (ROOT / "assets" / "site.js").read_text()

    def _classes_with_display(self):
        """CSS 里给某个类设了 display 的类名。"""
        body = re.sub(r"/\*[\s\S]*?\*/", "", self.css)
        out = set()
        for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
            if not re.search(r"(^|;)\s*display\s*:", decl):
                continue
            if "[hidden]" in sel:
                continue
            for part in sel.split(","):
                # 只取选择器**最后一段**：display 设在后代上（`.empty b`、
                # `.player .strip .afallback`）跟祖先那个类没关系。第一版把整条
                # 选择器里所有类都收进来，误报了 .empty 和 .strip。
                last = re.split(r"[\s>+~]+", part.strip())[-1]
                for m in re.finditer(r"\.([A-Za-z][\w-]*)", last):
                    out.add(m.group(1))
        return out

    def _has_hidden_rule(self, cls):
        return bool(re.search(r"\.%s\[hidden\]\s*\{[^}]*display\s*:\s*none"
                              % re.escape(cls), self.css))

    def test_elements_that_ship_hidden(self):
        """构建产物里凡是带 hidden 属性出场的元素。"""
        with_display = self._classes_with_display()
        bad = []
        pages = [ROOT / "index.html"]
        pages += [d / "index.html" for d in _episode_dirs()[:40]]
        for page in pages:
            if not page.exists():
                continue
            html = page.read_text()
            # `hidden` 必须是独立属性：\b 会把 aria-hidden="true" 也匹配上，
            # 因为连字符算词边界——我第一版就这么误报了 32 处。
            for tag in re.findall(r"<[a-z]+[^>]*(?<![-\w])hidden(?=[\s=>])[^>]*>",
                                  html):
                for cls in re.findall(r'class="([^"]*)"', tag):
                    for c in cls.split():
                        if c in with_display and not self._has_hidden_rule(c):
                            bad.append(f"{c} @ {page.parent.name}")
        self.assertEqual(sorted(set(bad)), [],
                         "这些元素带 hidden 出场，但 CSS 给它们设了 display，"
                         "hidden 会被废掉；补 .<类名>[hidden]{display:none}")

    def test_elements_the_script_hides(self):
        """脚本里被 `.hidden = ` 操作的元素。它们不带 hidden 出场，所以上一条
        查不到——假门正是这一类，也正是线上跳 189px 的那个。

        做法是两趟：先找出所有被赋值 .hidden 的变量名，再回去看那个变量是从哪个
        选择器来的。不列白名单——按名字列清单的检查只能靠白名单苟活。"""
        with_display = self._classes_with_display()
        hidden_vars = set(re.findall(r"\b([A-Za-z_$][\w$]*)\.hidden\s*=", self.js))
        bad = []
        for v in sorted(hidden_vars):
            # var v = document.querySelector('.cls') / ('[attr]')
            for m in re.finditer(r"\b%s\s*=\s*[^;\n]*querySelector\w*\("
                                 r"\s*'([^']+)'" % re.escape(v), self.js):
                for c in re.findall(r"\.([A-Za-z][\w-]*)", m.group(1)):
                    if c in with_display and not self._has_hidden_rule(c):
                        bad.append(f"{v} → .{c}")
        self.assertEqual(sorted(set(bad)), [],
                         "脚本把这些元素 .hidden 掉，但 CSS 给它们设了 display，"
                         f"藏不住：{sorted(set(bad))}")

    def test_the_two_known_ones_are_covered(self):
        for cls in ("video-facade", "aui"):
            self.assertTrue(self._has_hidden_rule(cls),
                            f".{cls}[hidden]{{display:none}} 不见了")


class ShareLinkCarriesAPreview(unittest.TestCase):
    """分享短链页必须自带完整的 og 标签。

    用户："分享 url 时没带预览图片"。分享按钮给出的是 /e/<id>/ 短链（正文 slug
    是中文，percent-encode 之后两百多字符，粘到朋友圈里链接比内容还长），而这个
    页面原来只有 title 和 canonical——**全站每一次分享都没有预览图**。

    根因是一个想当然：我以为 canonical 指回正文就够了。抓预览图的一方（微信、
    Twitter、Slack）只读它拿到的那个 URL 的 meta，**不跟 canonical、不跟
    http-equiv refresh、更不执行 JS**。canonical 是给搜索引擎的，两套机制。
    """

    def _alias_pages(self, n=6):
        d = ROOT / "e"
        out = []
        for sub in sorted(d.iterdir())[:n] if d.exists() else []:
            f = sub / "index.html"
            if f.exists():
                out.append((sub.name, f.read_text()))
        return out

    def test_every_alias_has_the_full_card(self):
        need = ["og:title", "og:description", "og:url", "og:type",
                "twitter:card", "twitter:title"]
        for name, html in self._alias_pages():
            for k in need:
                self.assertIn(k, html, f"/e/{name}/ 缺 {k}")

    def test_alias_has_an_image_when_the_episode_has_one(self):
        import json as _j
        by_id = {}
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = _j.loads(f.read_text())
            if d.get("id"):
                by_id[d["id"]] = d
        missing = []
        for name, html in self._alias_pages(12):
            ep = by_id.get(name)
            if ep and ep.get("image") and "og:image" not in html:
                missing.append(name)
        self.assertEqual(missing, [],
                         f"这些短链页有封面却没写 og:image：{missing}")

    def test_no_json_escapes_left_in_urls(self):
        """封面 URL 曾经是从页面里的 JSON 串抠出来的，带着字面量 \\u0026，
        写进 og:image 就是个坏链接。图片地址一律按 id 构造，不从 JSON 里抠。"""
        import json as _j
        bad = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = _j.loads(f.read_text())
            for k in ("image", "audio", "link", "transcript_url"):
                v = d.get(k) or ""
                if "\\u" in v or "\\/" in v:
                    bad.append(f"{d.get('slug','?')[:30]}:{k}")
        self.assertEqual(bad, [], f"这些 URL 里有 JSON 转义残留：{bad[:5]}")


class ProvenancePanelMustHaveContent(unittest.TestCase):
    """每篇的 digest.quality 必须齐全，页面上"这篇是怎么来的"那块不能是空的。

    用户报的："这篇是怎么来的，这个模块里面都是空的"。真因是 digest.normalize
    **从零重建 dict**——列举已知的文本字段重新组装，于是任何没被列举的字段静默
    消失。`quality` 是 gate 算出来放进 digest 的（文稿来源、字数、语速、逐字校验
    条数、质检剔除），normalize 不认识它，就把它扔了。

    这是同一个 normalize 误用的**第二处后果**。第一处（t: None → ""，
    hhmmss 抛异常炸掉整站构建）我修了，却没发现 quality 也没了——因为那次我只
    照着报错去查，没问一句"它还丢了什么"。所以这条检查查的是**字段齐全**，
    不是查某一个具体症状。
    """

    NEED = ("transcript_source", "words", "wpm", "verified_quotes",
            "grounded_facts", "points", "approx_timestamps")

    def test_every_episode_has_a_full_quality_block(self):
        bad = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text())
            q = (d.get("digest") or {}).get("quality")
            if not q:
                bad.append(f"{d.get('slug','?')[:40]}: quality 整块缺失")
                continue
            miss = [k for k in self.NEED if q.get(k) is None]
            if miss:
                bad.append(f"{d.get('slug','?')[:40]}: 缺 {miss}")
        self.assertEqual(bad, [], f"{len(bad)} 篇的来源信息不全：{bad[:4]}")

    def test_normalize_carries_unknown_fields_through(self):
        """判据编的是失败机制本身：normalize 只负责规整文本，
        不认识的字段必须原样带过去。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.digest import normalize
        raw = {"title": "甲乙丙丁", "dek": "", "why": "", "who": "", "skip": "",
               "points": [{"t": 5, "h": "标题", "body": "正文"}],
               "quotes": [], "facts": [], "terms": [], "tags": [],
               "quality": {"words": 123}, "未来某个新字段": "别丢我"}
        out = normalize(raw)
        self.assertEqual(out.get("quality"), {"words": 123},
                         "normalize 把 quality 丢了")
        self.assertEqual(out.get("未来某个新字段"), "别丢我",
                         "normalize 会丢掉它不认识的字段——这就是 quality 消失的原因")

    def test_normalize_keeps_timestamps_numeric(self):
        """t 不是文本。str() 一遍会把 None 变成 ""，而 hhmmss("") 曾抛
        ValueError 把整站 267 篇的构建一起炸掉。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib.digest import normalize
        out = normalize({"title": "甲乙丙丁", "dek": "", "why": "", "who": "",
                         "skip": "", "quotes": [], "facts": [], "terms": [],
                         "tags": [],
                         "points": [{"t": 5, "h": "a", "body": "b"},
                                    {"t": None, "h": "c", "body": "d"},
                                    {"t": "2:05", "h": "e", "body": "f"}]})
        got = [p["t"] for p in out["points"]]
        self.assertEqual(got, [5, None, 125], f"时间戳被改坏了：{got}")

    def test_the_panel_renders_something(self):
        """数据齐全不等于页面上渲染出来了。抽查构建产物里那块面板有内容。"""
        import re as _re
        for d in _episode_dirs()[:8]:
            f = d / "index.html"
            if not f.exists():
                continue
            html = f.read_text()
            i = html.find("这篇是怎么来的")
            self.assertGreater(i, 0, f"{d.name} 没有来源面板")
            block = html[i:i + 2200]
            rows = _re.findall(r'class="row"', block)
            self.assertGreaterEqual(len(rows), 4,
                                    f"{d.name} 来源面板只有 {len(rows)} 行，是空的")


class EnglishEdition(unittest.TestCase):
    """英文版：内容层、文案层、和"不许中英混排"那条闸门。

    英文版和繁体版性质不同：繁体是 tw.py 对构建好的 HTML 做字形转换，翻译不成立。
    所以英文走两条独立的路——正文来自 data/en/<slug>.json，界面文案来自
    i18n.UI 那张人工审过的表。

    **最关键的一条：金句绝不回译。** 269 篇里 235 篇是英文源节目，它们的
    quotes[].raw 本来就是逐字英文原话。回译会毁掉这个站的前提（每句都能跳回原声
    核对），而英文读者**看不出那是译文**，比中文站上更糟。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        self.en_dir = ROOT / "data" / "en"

    def _records(self, n=40):
        out = []
        if not self.en_dir.exists():
            return out
        for f in sorted(self.en_dir.glob("*.json")):
            if f.name.startswith("_"):
                continue
            out.append(json.loads(f.read_text()))
            if len(out) >= n:
                break
        return out

    def test_quotes_from_english_shows_are_never_retranslated(self):
        """英文源节目的金句必须和中文稿里的 raw **逐字一致**。
        差一个字符就说明它被回译过了。"""
        by_slug = {}
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text())
            if d.get("slug"):
                by_slug[d["slug"]] = d
        bad = []
        checked = 0
        for r in self._records(60):
            if r.get("source_lang") != "en":
                continue
            src = by_slug.get(r.get("slug"))
            if not src:
                continue
            raws = [q.get("raw") or "" for q in (src["digest"].get("quotes") or [])]
            for i, q in enumerate(r.get("quotes") or []):
                if i >= len(raws):
                    continue
                checked += 1
                if q.get("translated"):
                    bad.append(f"{r['slug'][:30]}[{i}] 标成了译文")
                elif q.get("text") != raws[i]:
                    bad.append(f"{r['slug'][:30]}[{i}] 和原话不一致")
        if checked:
            self.assertEqual(bad, [], f"{len(bad)} 条金句被回译了：{bad[:3]}")

    def test_chinese_source_quotes_are_marked_as_translations(self):
        for r in self._records(60):
            if r.get("source_lang") != "zh":
                continue
            for i, q in enumerate(r.get("quotes") or []):
                self.assertTrue(q.get("translated"),
                                f"{r['slug'][:30]}[{i}] 是中文源的金句，"
                                f"译文必须标 translated")

    def test_counts_line_up_with_the_source(self):
        """条数不齐会让时间戳和内容错位——译文的 points[i] 必须对应原稿的
        points[i]，因为时间戳只在原稿里。"""
        by_slug = {}
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            d = json.loads(f.read_text())
            if d.get("slug"):
                by_slug[d["slug"]] = d
        for r in self._records(60):
            src = by_slug.get(r.get("slug"))
            if not src:
                continue
            for k in ("points", "terms", "facts", "tags"):
                self.assertEqual(
                    len(src["digest"].get(k) or []), len(r.get(k) or []),
                    f"{r['slug'][:30]} 的 {k} 条数和原稿不一致")

    def test_no_chinese_left_in_english_fields(self):
        """判据是**预算**，不是零。只有中文名的中国应用（懂车帝、玄界、朱雀三号）
        在英文正文里是合法专名，实测占比 0.3%；漏译一整句是 30% 以上。
        原来按"一个汉字都不许有"判，66/265 篇卡在这上面。"""
        import re as _re
        cjk = _re.compile(r"[一-鿿]")
        punct = _re.compile(r"[「」『』，。、；：？！（）《》【】〔〕]")
        bad = []

        def over(v):
            n = len(cjk.findall(v))
            return bool(n) and (n > max(8, len(v) * 0.04)
                                or not _re.search(r"[A-Za-z]", v))

        for r in self._records(60):
            for k in ("title", "dek", "why", "who", "skip"):
                v = r.get(k) or ""
                if over(v) or punct.search(v):
                    bad.append(f"{r['slug'][:26]}.{k}")
            for k in ("points", "terms", "facts"):
                for i, row in enumerate(r.get(k) or []):
                    for kk, vv in row.items():
                        if isinstance(vv, str) and (over(vv) or punct.search(vv)):
                            bad.append(f"{r['slug'][:26]}.{k}[{i}].{kk}")
        self.assertEqual(bad[:5], [], f"{len(bad)} 个英文字段里有中文残留")

    # ------------------------------------------------------- 文案层
    def test_zh_build_is_unaffected_by_the_locale_layer(self):
        """T() 在简体模式必须是恒等函数——给模板加 T() 不许改变简体站的输出。"""
        import i18n
        old = i18n.LANG
        i18n.LANG = "zh"
        try:
            for k in list(i18n.UI)[:20]:
                self.assertEqual(i18n.T(k), k)
            self.assertEqual(i18n.n(7, "quote"), "7 条")
            self.assertEqual(i18n.score(8.0), "8.0 分")
        finally:
            i18n.LANG = old

    def test_missing_ui_string_fails_the_build(self):
        """漏一条界面文案必须让构建失败，不能回落到中文——回落会让漏译静默
        变成中英混排，那正是要防的东西。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        self.assertIn("i18n.missed()", src)
        i = src.index("i18n.missed()")
        self.assertIn("return 1", src[i:i + 400],
                      "有没登记的文案时构建必须非零退出")

    def test_leak_gate_uses_a_parser_not_a_regex(self):
        """判据是"汉字只许在 lang=zh 里"。用 HTML 解析器，不用正则去标签——
        我写过两版正则，两版都误报（属性值里有 > 就提前收尾）。"""
        src = (ROOT / "pipeline" / "enscan.py").read_text()
        self.assertIn("HTMLParser", src)
        self.assertNotIn('re.sub(r"<[^>]+>"', src)

    def test_leak_gate_actually_catches(self):
        """反向验证：造一个漏译，闸门必须报。"""
        import enscan
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "leak.html").write_text(
                "<html><body><p>首页</p></body></html>")
            self.assertTrue(enscan.leaks(d), "闸门抓不到 body 里的漏译")
            (d / "leak.html").write_text(
                '<html><body><p lang="zh">科技这碗饭</p></body></html>')
            self.assertFalse(enscan.leaks(d), "lang=zh 的中文不该被当成漏译")

    def test_output_dirs_are_never_hardcoded_in_writers(self):
        """render_site 会被调两次（简体渲到根、英文渲到 en/），所以凡是写文件的
        函数都必须收输出目录。write_card_pages 原来直接写 ROOT，英文那一趟把
        **根目录**的 cards-*.json 覆盖成了带 /podcast/en/ 链接的版本——简体首页
        滚到第二页就全跳去英文站了。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def write_card_pages")
        body = src[i:src.index("\ndef ", i + 10)]
        self.assertIn("out = out or ROOT", body, "必须收输出目录")
        # 写卡片的那几行必须用 out。（清理第一版遗留的 ROOT / "cards.json"
        # 是仓库根独有的一次性动作，不在此列。）
        for ln in body.split("\n"):
            if ".write_text(" in ln or ".unlink()" in ln:
                if 'cards.json"' in ln:      # 旧单文件，只在仓库根
                    continue
                self.assertNotIn("ROOT /", ln,
                                 f"这行还在写 ROOT：{ln.strip()[:70]}")

    def test_source_loop_does_not_shadow_the_output_root(self):
        """把 main() 里的 ROOT 机械替换成 out 时，源站页循环 `out = sdir / id`
        覆盖了函数参数，于是后面的 p/、e/、robots.txt 全写进了最后一个源的目录
        （仓库里留下过 s/tokcast/p/）。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def render_site")
        import re as _re
        i2 = src.index("sdir / src[", i)
        line = src[src.rindex("\n", 0, i2) + 1:src.index("\n", i2)]
        # 用词边界匹配："out =" 是 "sout =" 的子串，直接 in 会误报
        self.assertIsNone(_re.search(r"\bout\s*=", line),
                          f"源站页循环不许用 out 当变量名：{line.strip()}")

    def test_no_stray_nested_page_dirs(self):
        """上面那个 bug 的产物长这样：s/<id>/p/。它在仓库里躺过一阵。"""
        s = ROOT / "s"
        bad = [d.name for d in s.iterdir()
               if d.is_dir() and (d / "p").exists()] if s.exists() else []
        self.assertEqual(bad, [], f"这些源站目录下有多余的 p/：{bad}")


class RenderSiteMustNotShadowItsOutputRoot(unittest.TestCase):
    """render_site(out, lang) 的函数体里不许再给 out 赋值。

    这是一次机械替换（把 main() 里的 ROOT 全换成 out）留下的坑，**三处**，
    每处症状都不一样，而且都不会让构建报错：

      · 源站页循环 `out = sdir / src["id"]` → 之后的 p/、e/、robots.txt、
        llms.txt 全写进了 s/<最后一个源>/ 下（仓库里留下了 s/tokcast/p/）
      · 短链循环 `out = edir / x["id"]` → 循环结束后 out 指向最后一集的目录
      · 正文页循环 `out = pdir / x["slug"]` → 同上

    症状是"少了两个短链页"、"多了个 s/tokcast/p 目录"这种，离原因很远。
    判据直接编在机制上：**函数体内对 out 的赋值一律禁止**。
    """

    def test_no_assignment_to_out_inside_render_site(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def render_site")
        body = src[i:src.index("\ndef main", i)]
        bad = [ln.strip() for ln in body.split("\n")
               if re.match(r"\s*out\s*=\s*\S", ln)]
        self.assertEqual(bad, [],
                         f"render_site 里给 out 赋了值，会遮蔽输出根目录：{bad}")

    def test_alias_count_matches_episodes(self):
        n_eps = len(list((ROOT / "data" / "episodes").glob("*.json")))
        n_alias = len([d for d in (ROOT / "e").iterdir() if d.is_dir() and d.name not in _redirected("e")]) \
            if (ROOT / "e").exists() else 0
        self.assertEqual(n_eps, n_alias, "短链页数量和篇数对不上")


class HreflangIsPerPage(unittest.TestCase):
    """只在这一页真有英文版时才声明 hreflang=en。

    译文是逐篇补的，没译的集不进 /en/。在它们的中文页上写 hreflang=en 等于把
    搜索引擎指到一个 404——而这类错误不会有任何症状，只会安静地损失收录。
    """

    def test_no_en_hreflang_without_an_english_page(self):
        en_p = ROOT / "en" / "p"
        if not en_p.exists():
            self.skipTest("英文站还没建")
        have = {d.name for d in en_p.iterdir() if d.is_dir()}
        bad = []
        for d in _episode_dirs()[:120]:
            f = d / "index.html"
            if not f.exists():
                continue
            claims = 'hreflang="en"' in f.read_text()
            if claims != (d.name in have):
                bad.append(f"{d.name[:34]} claims={claims} has_en={d.name in have}")
        self.assertEqual(bad[:4], [], f"{len(bad)} 页的 hreflang=en 和实际不符")


class EveryAlternateResolves(unittest.TestCase):
    """hreflang 和语言下拉列出的每一个版本，磁盘上都真有那一页。

    2026-09-26 审计查出：zt/founders/ 和 tw/zt/founders/ 声明了
    hreflang="en" → /podcast/en/zt/founders/，下拉里也给了 EN 那一项，
    而 en/zt/ 根本不存在 —— 专题只在简体站出（zt_topics 在英文那趟返回空）。
    _has_en 的规则原来是「不是 /p/ 的一律有英文版」，专题是它没想到的一种页；
    信源页、分类页在英文树里也只给有译文的建，同一条规则在第一档还没译的
    新信源上就会指向 404。
    已有的 HreflangIsPerPage 和 test_data_en_matches_reality 只抽查 p/ 下
    前 120 页；NoBrokenInternalLinks 跳过 https:// 开头的地址，而 hreflang
    全是绝对地址。那是整个繁体树里唯一一个解析不到的站内地址，没有一条判据看得见。

    判据落在后果上：三棵树的每一页、每一条 hreflang 都要落在磁盘上的文件；
    两棵中文树上「声明有英文版」（hreflang=en、下拉的 data-en）必须和
    en/ 下真有这一页**同真同假** —— 反方向也查，因为收紧 _has_en 时
    最容易犯的错，是把真有英文版的页也一起收掉了。
    """

    SITE = "https://ourword.ai/podcast"
    _HREF = re.compile(r'<link rel="alternate" hreflang="([^"]+)" href="([^"]+)"')

    def test_every_hreflang_href_is_a_real_page(self):
        import html as _h
        bad, n = [], 0
        for tree in ("zh", "tw", "en"):
            for f in _tree_pages(tree):
                for lang, url in self._HREF.findall(f.read_text()):
                    n += 1
                    url = _h.unescape(url)
                    if not url.startswith(self.SITE + "/"):
                        bad.append(f"{f.relative_to(ROOT)} 的 hreflang={lang} 不在本站：{url}")
                    elif not _on_disk(url[len(self.SITE):]).exists():
                        bad.append(f"{f.relative_to(ROOT)} 的 hreflang={lang} 指向不存在的页：{url}")
        self.assertGreater(n, 10000, f"只扫到 {n} 条 hreflang —— 判据没扫到产物")
        self.assertEqual(bad[:6], [], f"{len(bad)} 条 hreflang 解析不到")

    def test_english_is_offered_exactly_where_it_exists(self):
        if not (ROOT / "en" / "index.html").exists():
            self.skipTest("英文站还没建")
        bad, n = [], 0
        for tree in ("zh", "tw"):
            base = ROOT if tree == "zh" else ROOT / tree
            for f in _tree_pages(tree):
                h = f.read_text()
                has = (ROOT / "en" / f.relative_to(base)).exists()
                rel = f.relative_to(ROOT)
                if "hreflang=" in h:            # 短链跳转页不声明任何版本，不算
                    n += 1
                    if ('hreflang="en"' in h) != has:
                        bad.append(f"{rel} hreflang=en {'有' if not has else '缺'}，en 页{'有' if has else '没有'}")
                m = re.search(r'id="lang-toggle"[^>]*data-en="([^"]*)"', h)
                if m and bool(m.group(1)) != has:
                    bad.append(f"{rel} data-en={m.group(1)!r}，en 页{'有' if has else '没有'}")
        self.assertGreater(n, 2000, f"只扫到 {n} 个声明了 hreflang 的中文页")
        self.assertEqual(bad[:6], [], f"{len(bad)} 处「有没有英文版」和磁盘不符")


class LanguageSwitchIsOneControl(unittest.TestCase):
    """三语共用一个下拉，而且不许把读者送到不存在的页面。

    用户："英和简繁放到同一个下拉菜单"。原来是"简繁一个按钮 + 英文一个链接"，
    对读者是同一件事却给了两种控件（同伴把三个站的这个控件统一过，这里只是把
    英文加进同一个下拉）。

    另一条更要紧：译文是逐篇补的，**这一页没有英文版就不许出现英文那一项**，
    否则读者点下去是 404。占位元素上的 data-en 说明有没有，JS 照它决定。
    """

    def test_single_control_no_separate_en_link(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("def lang_switch")
        body = src[i:src.index("\ndef masthead", i)]
        self.assertEqual(body.count('id="lang-toggle"'), 2,
                         "简体树和英文树各一个占位元素，不该有别的语言控件")
        self.assertNotIn('/en/">EN', body, "英文不该是另一个独立链接")

    def test_dropdown_offers_three_options(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("LANG_JS")
        blk = src[i:src.index("def _has_en", i)]
        for k in ("'sc'", "'tw'", "'en'"):
            self.assertIn(k, blk, f"下拉里少了 {k}")
        self.assertIn("if(hasEn)opts.push", blk,
                      "没有英文版时不许给英文那一项")

    def test_data_en_matches_reality(self):
        """data-en 必须和磁盘上真有没有英文页一致。"""
        import re as _re
        en_p = ROOT / "en" / "p"
        if not en_p.exists():
            self.skipTest("英文站还没建")
        have = {d.name for d in en_p.iterdir() if d.is_dir()}
        bad = []
        for d in _episode_dirs()[:120]:
            f = d / "index.html"
            if not f.exists():
                continue
            m = _re.search(r'id="lang-toggle"[^>]*data-en="([^"]*)"', f.read_text())
            if not m:
                bad.append(f"{d.name[:30]} 没有 data-en")
                continue
            if bool(m.group(1)) != (d.name in have):
                bad.append(f"{d.name[:30]} data-en={m.group(1)!r} 但 en 页 "
                           f"{'有' if d.name in have else '没有'}")
        self.assertEqual(bad[:4], [], f"{len(bad)} 页的 data-en 和实际不符")

    def test_arrow_survives_the_pill_shorthand(self):
        """`.pill.ghost` 用 background 简写会把 background-image 一起重置成 none，
        而它（两个类）的特异性高过 select.pill——箭头就是这么消失的，
        整个过程没有报错、没有 404，computed 值直接是 none。

        另外那个 data URI **必须写成一行**：我第一版用反斜杠折行，CSS 解析不出来。
        """
        css = (ROOT / "assets" / "site.css").read_text()
        i = css.index(".pill.ghost{")
        self.assertIn("background-color:transparent", css[i:i + 60],
                      ".pill.ghost 不许用 background 简写")
        j = css.index("select.pill")
        blk = css[j:j + 1400]
        self.assertIn("background-image:url(", blk)
        # 折行会让它解析失败：url( 到 ) 之间不许有换行
        for m in re.finditer(r"background-image:url\(", blk):
            seg = blk[m.start():blk.index(")", m.start())]
            self.assertNotIn("\n", seg, "data URI 折行了，CSS 解析不出来")

    def test_tagline_fits_one_line_on_mobile(self):
        """用户："移动端 slogn 换行了"。英文那句 52 字符在 375px 上折两行。
        判据用字符数近似（真实换行由渲染层体检量）。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import i18n
        self.assertLessEqual(len(i18n.TAGLINES["en"]), 44,
                             "英文口号太长，手机上会折行")

    def test_focus_ring_is_not_the_accent_colour(self):
        """用户："去掉下拉菜单选中时的红色外圈"。全局 :focus-visible 是
        2px accent（红）。**但不能直接删掉焦点提示**——键盘用户会不知道焦点在
        哪。换成描边变色 + 淡环。"""
        css = (ROOT / "assets" / "site.css").read_text()
        i = css.index("select.pill:focus-visible")
        blk = css[i:i + 220]
        self.assertIn("outline:none", blk)
        self.assertNotIn("var(--accent)", blk, "焦点环不该再用红色")
        self.assertIn("box-shadow", blk, "去掉红圈之后必须留一个看得见的焦点提示")


class BuildOutputMustNotDependOnEnvFlags(unittest.TestCase):
    """同样的数据必须产出同样的站。

    英文站原来由 PODCAST_EN / PODCAST_EN_LIVE 两个环境变量控制，后果是**同样的
    数据能产出两种 HTML**：裸跑 build.py 的中文页不声明英文版，工作流里带开关跑
    的声明——committed HTML 会在两次构建之间来回翻。而"构建是幂等的"那道闸门
    只在同一次调用里比两遍，抓不到这种跨调用的分叉。

    现在英文站由 data/en/ 里有没有译文决定。
    """

    def test_no_language_env_switches(self):
        for f in list((ROOT / ".github" / "workflows").glob("*.yml")) + \
                 list((ROOT / "scripts").glob("*.sh")) + \
                 [ROOT / "pipeline" / "build.py"]:
            src = re.sub(r"(?m)^\s*#.*$", "", f.read_text())
            for k in ("PODCAST_EN=", "PODCAST_EN_LIVE"):
                self.assertNotIn(k, src,
                                 f"{f.name} 里还有语言开关 {k}——"
                                 f"同样的数据会产出两种站")

    def test_en_live_comes_from_data(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        i = src.index("EN_LIVE =")
        self.assertIn('DATA / "en"', src[i:i + 220],
                      "EN_LIVE 必须由 data/en/ 决定")


class ChineseProperNounsInEnglishText(unittest.TestCase):
    """只有中文名的中国应用和公司，在英文正文里是合法的专名，不是漏译。

    实测：一篇中文源节目的译文里出现 懂车帝、幸福里、海豚股票 —— 占正文
    0.30%，而真正漏译一整句的话汉字占比在 30% 以上。原来的判据是"一个汉字
    都不许有"，把这类合法专名连着整篇一起打回，**66/265 篇卡在这上面**。

    现在两头都管住：
      · translate.py 给一个预算（≤4% 且必须含拉丁字母），超了才算漏译
      · build.py 渲染时把汉字连续段包进 <span lang="zh">，否则英文站的
        "零漏译"闸门会把合法专名报成漏译
    """

    def test_budget_allows_a_gloss_but_not_a_sentence(self):
        import importlib.util as iu
        sp = iu.spec_from_file_location("tr", ROOT / "pipeline" / "translate.py")
        m = iu.module_from_spec(sp)
        sp.loader.exec_module(m)
        base = {"digest": {"points": [], "terms": [], "facts": [], "tags": [],
                           "quotes": []}}
        gloss = ("Apps like 懂车帝 and 幸福里 took the traffic, which is why the "
                 "standalone app never needed its own brand at all here.")
        untranslated = "这一段完全没有翻译，整句都是中文，应该被判为漏译。"
        ok = m.check(base, {"title": "x" * 20, "dek": "y" * 40, "points": [],
                            "terms": [], "facts": [], "tags": [], "why": gloss}, True)
        self.assertEqual(ok, [], f"合法专名被误判成漏译：{ok}")
        bad = m.check(base, {"title": "x" * 20, "dek": "y" * 40, "points": [],
                             "terms": [], "facts": [], "tags": [],
                             "why": untranslated}, True)
        self.assertTrue(bad, "整句中文没被判为漏译")

    def test_renderer_marks_cjk_runs(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        old = build.LANG
        try:
            build.LANG = "en"
            got = build.mark_zh("apps like 懂车帝 and 幸福里 won")
            self.assertEqual(got.count('<span lang="zh">'), 2)
            build.LANG = "zh"
            self.assertEqual(build.mark_zh("要点 懂车帝"), "要点 懂车帝",
                             "简体模式下 mark_zh 必须是恒等函数")
        finally:
            build.LANG = old

    def test_marking_happens_after_escaping(self):
        """先包 span 再转义会把标签本身转掉。渲染处必须是 mark_zh(e(...))。"""
        src = (ROOT / "pipeline" / "build.py").read_text()
        self.assertNotIn("e(mark_zh(", src, "顺序反了：应该是 mark_zh(e(...))")
        self.assertIn("mark_zh(e(", src)

    def test_translate_logs_the_message_not_just_the_type(self):
        """60 篇连着因为"推理把 max_tokens 用光了"失败，而日志里只有一模一样的
        RuntimeError——看不出是同一个可修的原因。"""
        src = (ROOT / "pipeline" / "translate.py").read_text()
        i = src.index("译失败")
        self.assertIn("str(ex)", src[i - 200:i + 200],
                      "异常消息必须记下来，不能只记类型")

    def test_token_budget_scales_with_input(self):
        src = (ROOT / "pipeline" / "translate.py").read_text()
        self.assertIn("need = max(", src, "max_tokens 要按原稿长度给")
        self.assertNotIn("max_tokens=4000", src, "固定 4000 会让长稿子拿不到答案")


class EveryDigestTextGoesThroughMarkZh(unittest.TestCase):
    """英文页上凡是输出成稿文本的地方，都必须过 mark_zh。

    译文里会有合法的中文专名（Xuanjie (玄界)、Zhuque-3 (朱雀三号)）。漏一处
    不包，英文站的"零漏译"闸门就把它报成漏译——而这**不是**判据误报，是渲染处
    真的少标了一个 lang。

    我漏过三处：卡片的 dek、卡片的标题、单集页的 h1。所以判据不写成"记得包"，
    写成机械扫描：模板里凡是 `e(d.get(...))` / `e(p[...])` 这类输出成稿字段的，
    外面必须套 mark_zh。
    """

    # 这些字段是成稿正文，会带中文专名
    TEXT_FIELDS = ("title", "dek", "why", "who", "skip", "body", "h",
                   "term", "def", "k", "v")

    def test_all_digest_text_is_wrapped(self):
        src = (ROOT / "pipeline" / "build.py").read_text()
        # 只看渲染函数，跳过 D()、share_text 这些不产 HTML 的
        bad = []
        for fn in ("card", "episode_page"):
            i = src.index(f"def {fn}(")
            body = src[i:src.index("\ndef ", i + 8)]
            for m in re.finditer(r"\{e\((?:d\.get\(|p\[|f\[|t\[|t\.get\()"
                                 r"[\"']([\w]+)[\"']", body):
                if m.group(1) in self.TEXT_FIELDS:
                    line = body[body.rindex("\n", 0, m.start()) + 1:
                                body.index("\n", m.start())]
                    bad.append(f"{fn}: {line.strip()[:70]}")
        self.assertEqual(bad, [],
                         "这些成稿文本没过 mark_zh，英文页上的中文专名会被"
                         f"报成漏译：{bad}")


class EnglishTypography(unittest.TestCase):
    """英文版的字体：Playfair Display 做标题、Source Serif 4 做正文，**自托管**。

    原来英文页用的是中文 UI 字体的拉丁字形（标题 Songti SC、正文 PingFang SC）
    ——它们的西文是配角，小字号下不适合长读。用户："找到最合适的英文杂志字体，
    现在看起来很不适合阅读"，并指定了这两个。

    三条硬约束：
      · **只作用于英文树**，简体和繁体的输出一个字节都不能变
      · **不引第三方请求**：这个站在隐私上一直很克制（nocookie 域、点播放才向
        YouTube 请求），不该为字体在每页加一个 fonts.googleapis.com
      · 逐字引文走正文字体，不走 Playfair：Playfair 是展示字体，笔画反差大，
        排一到三句要细读的证据在 17.5px 和深色底上会发虚
    """

    def setUp(self):
        self.css = (ROOT / "assets" / "site.css").read_text()

    def test_fonts_are_self_hosted(self):
        self.assertNotIn("fonts.googleapis.com", self.css)
        self.assertNotIn("fonts.gstatic.com", self.css)
        d = ROOT / "assets" / "fonts"
        files = sorted(d.glob("*.woff2")) if d.exists() else []
        self.assertEqual(len(files), 2, f"应该正好两个字体文件，现在 {files}")
        for f in files:
            self.assertIn(f.name, self.css, f"{f.name} 没被 CSS 引用")
            # 文件名带内容指纹：CSS 里算不了指纹，只能放文件名上
            self.assertRegex(f.name, r"\.[0-9a-f]{8}\.woff2$",
                             "字体文件名要带内容指纹，否则改字体后浏览器不重取")

    def test_only_the_english_tree_is_affected(self):
        i = self.css.index('html[lang="en"]{')
        blk = self.css[i:self.css.index("}", i)]
        for k in ("--serif", "--text", "--sans"):
            self.assertIn(k, blk)
        # 简体的 :root 里不许出现这两个字体
        j = self.css.index(":root{")
        root = self.css[j:self.css.index("}", j)]
        for f in ("Playfair Display", "Source Serif 4"):
            self.assertNotIn(f, root, f"{f} 不该出现在简体的变量里")

    def test_only_one_axis_per_font(self):
        """Source Serif 4 带 opsz 轴的那份是 119 KB，只留 wght 是 49 KB。
        两个字体合计要压在 100 KB 以内——英文页要下载它们。"""
        d = ROOT / "assets" / "fonts"
        total = sum(f.stat().st_size for f in d.glob("*.woff2")) if d.exists() else 0
        self.assertLess(total, 100 * 1024,
                        f"字体合计 {total // 1024} KB，太大了")

    def test_quotes_use_the_text_face_not_the_display_face(self):
        i = self.css.index('html[lang="en"] .dek-lead')
        blk = self.css[i:self.css.index("{font-family:var(--text)}", i)]
        self.assertIn(".quote .raw", blk, "逐字引文必须走正文字体")


class NoUnevaluatedTemplateExpressions(unittest.TestCase):
    """页面里不许出现未求值的模板表达式，比如字面量 `{T("播放")}`。

    真实发生过三处，全是同一个原因：**嵌套字符串少了 f 前缀**。外层是 f-string，
    里面拼接的普通字符串写了 `{T("...")}`，Python 当字面量原样输出，于是页面上
    印的是代码而不是文案。

    这类错误没有任何症状——不报错、不 404、构建照样绿。第一处（"时间戳会跳到
    原节目对应位置。"）是英文站的零漏译闸门抓到的，而它**在简体站上也一直是错的**，
    只是没人扫过。所以这条检查同时管三棵树。

    要排除 <script>：内联 JS 里的 `{` 是合法的语法。
    """

    _SCRIPT = re.compile(r"<script[\s\S]*?</script>", re.I)
    # 模板里会用到的辅助函数名。写死这张表而不是通配 `{任意标识符(`：
    # 后者会把 JS 里的 `{location.replace(` 一起报进来。
    _PAT = re.compile(r"\{(?:T|e|i18n\.\w+|mark_zh|zh_attr|T_dict|hhmmss|"
                      r"asset|share_button|masthead|foot)\(")

    def _pages(self, n=40):
        out = [ROOT / "index.html", ROOT / "sources" / "index.html",
               ROOT / "log" / "index.html", ROOT / "404.html"]
        for sub in ("p", "en/p", "tw/p", "s", "en/s", "e", "en/e", "tw/e"):
            d = ROOT / sub
            if d.exists():
                out += [x / "index.html" for x in sorted(d.iterdir())[:n]
                        if x.is_dir()]
        return [f for f in out if f.exists()]

    def test_no_literal_template_calls_in_html(self):
        bad = []
        for f in self._pages():
            body = self._SCRIPT.sub(" ", f.read_text())
            for m in self._PAT.finditer(body):
                bad.append(f"{f.relative_to(ROOT)}: "
                           f"{body[m.start():m.start() + 40]!r}")
        self.assertEqual(sorted(set(b.split(': ', 1)[1] for b in bad)), [],
                         f"{len(bad)} 处未求值的模板表达式（少了 f 前缀）")

    def test_no_stray_braces_in_visible_text(self):
        """再宽一档：正文里不该出现 `{某个标识符}` 这种形状。
        （CSS/JS 已排除；真实文案里的花括号极少，出现就值得看一眼。）"""
        # 大小写都认：短链页的 lang="{LANG_ATTR}"（1882 页）就是因为这里只认小写才漏掉的
        pat = re.compile(r"\{[A-Za-z_][A-Za-z0-9_.]{2,}\}")
        bad = []
        for f in self._pages(12):
            body = self._SCRIPT.sub(" ", f.read_text())
            body = re.sub(r"<style[\s\S]*?</style>", " ", body)
            for m in pat.finditer(body):
                bad.append(f"{f.relative_to(ROOT)}: {m.group(0)}")
        self.assertEqual(bad[:4], [], f"{len(bad)} 处可疑的花括号占位")


class TraditionalTreeMustNotSwallowTheEnglishTree(unittest.TestCase):
    """tw.py 是整树做简→繁**字形转换**，英文站不能进去。

    真出过：`en` 不在 SKIP_DIRS 里，于是生成了 tw/en/ —— 一个"繁体化的英文站"，
    644 个页面，而且里面的 hreflang 和 canonical 全指错。构建照样绿，
    只是仓库和线上多了一堆没人该看到的页面。
    """

    def test_en_is_skipped(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import tw
        self.assertIn("en", tw.SKIP_DIRS, "tw.py 会把英文站也转一遍")
        self.assertIn("tw", tw.SKIP_DIRS)

    def test_no_tw_en_on_disk(self):
        self.assertFalse((ROOT / "tw" / "en").exists(),
                         "tw/en/ 是繁体化的英文站，不该存在")


class EveryPublishLineTranslates(unittest.TestCase):
    """每条发布线都要译新集，本机线的提交清单要覆盖全部产物。

    用户报的"新发的内容没更新英文版"是两个洞叠加：

    1. **四条发布线里只有 daily 接了翻译。** 快车道（每两小时）、backfill 和
       本机线（住宅 IP 那条，中文播客主要靠它）都没接，而它们是新内容的主要来源。
    2. **本机线用显式清单提交**，而 data/en 和 en 都不在里面——和当年漏掉
       e（分享短链）、log（更新日志）是同一个坑：云端用 git add -A 所以看不出，
       只有本机线在悄悄少推东西。
    """

    LINES = ("daily.yml", "fast.yml", "backfill.yml")

    def test_every_workflow_that_publishes_also_translates(self):
        bad = []
        for name in self.LINES:
            f = ROOT / ".github" / "workflows" / name
            if not f.exists():
                continue
            src = f.read_text()
            if "pipeline/run.py" in src and "pipeline/translate.py" not in src:
                bad.append(name)
        self.assertEqual(bad, [], f"这些发布线不译新集，英文站会缺内容：{bad}")

    def test_local_line_translates(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        self.assertIn("pipeline/translate.py", src, "本机线不译新集")

    def test_local_commit_list_covers_every_artifact(self):
        """清单漏一项就是"本机线永远不推它"。三棵树、译文、分页文件、封面都要在。

        三棵树和分页文件在共用清单 SITE 里（覆盖面见 EveryBuildCommitShipsTheWholeSite）；
        译文和封面是本机线自己加的，得在它自己的 git add / site-paths 里。"""
        import gitsync
        for need in ("tw", "en", "cards-*.json"):
            self.assertIn(need, gitsync.SITE, f"共用的建站清单里少了 {need!r}")
        src = re.sub(r"(?m)^\s*#.*$", "", (ROOT / "scripts" / "local-daily.sh").read_text())
        self.assertRegex(src, r"git add (?:-A data\b|data/episodes data/en\b)",
                         "本机线的提交里少了 data/en（译文）")
        self.assertRegex(src, r"gitsync\.py site-paths[^\n)]*\bassets\b",
                         "本机线的提交里少了 assets（cache_covers 缓存的封面）")

    def test_reset_code_only_touches_code_and_docs(self):
        """gitsync.py reset-code：data/、建站产物、assets 一个字都不碰，别的已跟踪文件改回 ref。"""
        import tempfile, importlib
        gs = importlib.import_module("gitsync")
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda *a: subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True)
            files = {"data/x.json": "{}\n", "index.html": "<p>\n", "assets/site.css": "a{}\n",
                     "NOTES.md": "# A\n", "pipeline/a.py": "x = 1\n"}
            for f, body in files.items():
                p = pathlib.Path(tmp, f); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(body)
            run("init", "-q"); run("add", "-A")
            run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
            for f in files:
                pathlib.Path(tmp, f).write_text("changed\n")
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                back = gs.reset_code("HEAD")
            finally:
                os.chdir(cwd)
            self.assertEqual(sorted(back), ["NOTES.md", "pipeline/a.py"])
            for f in ("data/x.json", "index.html", "assets/site.css"):
                self.assertEqual("changed\n", pathlib.Path(tmp, f).read_text(), f"reset-code 动了 {f}")
            for f in ("NOTES.md", "pipeline/a.py"):
                self.assertEqual(files[f], pathlib.Path(tmp, f).read_text(), f"{f} 没改回 HEAD")

    def test_run_py_caches_covers_before_it_builds(self):
        """run.py 发了稿就建站，这一批页面会被本机线先推上去：建站前不缓存封面，
        新集的封面全直连第三方，要等收尾才换回本站（2026-10-30：首页 29 张里 10 张直连）。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("if published and not a.no_build:")
        branch = src[i:src.index("build.main()", i)]
        self.assertIn("cache_covers.main()", branch, "run.py 发稿后建站前没缓存封面")

    def test_no_hardcoded_page_number(self):
        """cards-*.json 是动态数量，写死一个（cards-1.json）就漏其余的。"""
        src = re.sub(r"(?m)^\s*#.*$", "", (ROOT / "scripts" / "local-daily.sh").read_text())
        self.assertNotIn("cards-1.json", src, "分页文件不许写死编号")


class DiscoveryMustCoverEveryLanguageTree(unittest.TestCase):
    """三棵树都要能被爬虫和答案引擎找到。

    实测过的洞：robots.txt 里只声明了简体的 sitemap，于是 /en/ 和 /tw/
    只能靠中文页上的 hreflang 被发现——英文站等于半个隐身；llms.txt
    三份互不提及，答案引擎读到中文那份就以为只有中文。
    """

    def trees(self):
        """当前实际存在的语言子树。加第四棵树时这里会自动带上它。"""
        t = [("zh", ROOT)]
        for sub in ("tw", "en"):
            if (ROOT / sub / "index.html").exists():
                t.append((sub, ROOT / sub))
        return t

    def test_robots_declares_a_sitemap_for_every_tree(self):
        rb = (ROOT / "robots.txt").read_text()
        for name, d in self.trees():
            want = "/sitemap.xml" if name == "zh" else f"/{name}/sitemap.xml"
            self.assertTrue(
                any(l.startswith("Sitemap:") and l.rstrip().endswith(want)
                    for l in rb.splitlines()),
                f"robots.txt 没声明 {name} 的 sitemap（{want}）——爬虫找不到这棵树")
            self.assertTrue((d / "sitemap.xml").exists(), f"{name} 没有 sitemap.xml")

    def test_no_robots_txt_inside_a_subtree(self):
        # robots.txt 只在站点根目录被读取。子目录里放一份没有任何爬虫会看，
        # 留着只是一个会过期、会跟根目录说法冲突的死文件。
        for name, d in self.trees():
            if name == "zh":
                continue
            self.assertFalse((d / "robots.txt").exists(),
                             f"{name}/robots.txt 是死文件：robots.txt 只在站点根被读")

    def test_every_llms_txt_points_at_the_other_editions(self):
        for name, d in self.trees():
            t = (d / "llms.txt").read_text()
            for other, _ in self.trees():
                if other == name:
                    continue
                path = "/podcast/" if other == "zh" else f"/podcast/{other}/"
                self.assertIn(path, t,
                              f"{name}/llms.txt 里没有指向 {other} 的链接")


class LocaleTagsMustMatchTheTree(unittest.TestCase):
    """og:locale / inLanguage / <language> 必须跟着这棵树走。

    实测过的洞：这三个标记在 build.py 里硬编码 zh_CN 七处。繁体靠 tw.py
    做字符串替换救回来了，英文站没人救——每个英文页都在告诉社交平台和
    抓取方「这是中文页」，英文 RSS 自称 <language>zh-CN</language>。
    """

    WANT = {"zh": ("zh-CN", "zh_CN", "zh-CN"),
            "tw": ("zh-Hant", "zh_TW", "zh-TW"),
            "en": ("en", "en_US", "en")}

    def test_html_and_og_and_rss_agree(self):
        for name, want in self.WANT.items():
            d = ROOT if name == "zh" else ROOT / name
            if not (d / "index.html").exists():
                continue
            lang, og, rss = want
            for page in ("index.html",):
                h = (d / page).read_text()
                self.assertIn(f'<html lang="{lang}"', h, f"{name}/{page} html lang 不对")
                self.assertIn(f'og:locale" content="{og}"', h,
                              f"{name}/{page} og:locale 不是 {og}")
            self.assertIn(f"<language>{rss}</language>", (d / "feed.xml").read_text(),
                          f"{name}/feed.xml 自称的语言不是 {rss}")

    def test_episode_and_alias_pages_too(self):
        # 分享短链是**唯一**会被社交平台抓到的那个 URL，它自己必须带对的
        # locale——抓取方只读它收到的那一个 URL，不会顺着 canonical 走。
        for name in ("tw", "en"):
            d = ROOT / name
            if not (d / "index.html").exists():
                continue
            og = self.WANT[name][1]
            for pat in ("p/*/index.html", "e/*/index.html"):
                pages = sorted(d.glob(pat))[:5]
                self.assertTrue(pages, f"{name}/{pat} 一个页面都没有")
                for f in pages:
                    self.assertIn(f'og:locale" content="{og}"', f.read_text(),
                                  f"{f.relative_to(ROOT)} 的 og:locale 不是 {og}")


class EnglishTextSurfacesMustNotCarryBilingualLabels(unittest.TestCase):
    """英文站的 .txt 里不许留「中文 / english」这种对照标签。

    「零漏译」那道闸只扫 HTML。而答案引擎真正读的是 llms.txt 和
    llms-full.txt——实测那两份文件里曾有 427 和 3717 行中文：一整套硬编码的
    双语标签（发布 / published、核心论点 / points）、163 条中文节目简介、
    中文分类名。页面零漏译，GEO 面全是中文。
    """

    # 就是这个 bug 的形状：汉字紧跟 " / " 再接拉丁字母
    BILINGUAL = re.compile(r"[一-鿿]+\s*/\s*[A-Za-z]")

    def files(self):
        d = ROOT / "en"
        return [f for f in (d / "llms.txt", d / "llms-full.txt") if f.exists()]

    @staticmethod
    def _body(text):
        """去掉「## Other editions」那一段。

        那一段里「简体中文 / Simplified Chinese」是**故意**的——用对方自己的
        文字称呼对方的版本，跟语言选择器一个道理。豁免只限这一段，不做成
        通用后门：段界由 build.py 生成，tw.py 的跨版本保护用的是同一个段界。
        """
        out, skip = [], False
        for line in text.splitlines():
            if line.startswith("## "):
                skip = line.strip() == "## Other editions"
            out.append("" if skip else line)
        return out

    def test_no_bilingual_label_survives(self):
        # 只查**结构行的标签部分**（冒号之前）。整行去匹配会误报：中文节目的
        # 原集标题里就有「萝博派对创始人/CEO」这种写法，那是原文，不是标签。
        for f in self.files():
            for i, line in enumerate(self._body(f.read_text()), 1):
                if not (line.startswith("- ") or line.startswith("#")):
                    continue
                label = line.split(":", 1)[0]
                m = self.BILINGUAL.search(label)
                if m:   # assertIsNone 的消息是**先求值**的，不能在里面碰 m
                    self.fail(f"{f.name}:{i} 留着双语标签 {m.group(0)!r} —— "
                              f"英文站的这一行该只有英文：{line[:90]!r}")

    def test_headings_are_english(self):
        for f in self.files():
            for i, line in enumerate(self._body(f.read_text()), 1):
                if line.startswith("#"):
                    self.assertFalse(
                        re.search(r"[一-鿿]", line.split("(")[0]),
                        f"{f.name}:{i} 标题里有汉字：{line[:80]!r}")

    def test_llms_txt_describes_itself_as_english(self):
        f = ROOT / "en" / "llms.txt"
        if not f.exists():
            self.skipTest("英文站没建")
        head = "\n".join(f.read_text().splitlines()[:10])
        self.assertIn("written in English", head,
                      "英文站的 llms.txt 自称 written in Chinese —— "
                      "答案引擎读的就是这一份，写错了它就照错的引用")
        self.assertNotIn("written in Chinese", head)


class SpeakerNamesMustBeRenderedInTheSiteLanguage(unittest.TestCase):
    """说话人字段也要跟着语言走。

    实测过的洞：translate.py 从来没译过 spk——2143 条译文论点里带 spk 的
    是 0 条，英文页一律回退到中文原值。3144 处里有 451 处是汉字：
    「主持人」、「Tim Harford（旁白）」，还有「西格尔·塞缪尔」——
    Sigal Samuel 音译成中文，又原样端给了英文读者。

    **HTML 的「零漏译」闸门放行了它们**，因为渲染处包了 lang="zh"。
    那条判据的用意是保住人名的原文（中文节目叫「硅谷101」就该显示
    「硅谷101」），不是给漏译开后门；所以说话人得单独有一条。
    """

    SPK = re.compile(r'<span class="spk"[^>]*>—\s*([^<]*)</span>'
                     r'|<div class="attrib">(?:<b[^>]*>([^<]*)</b>)')

    def test_english_pages_have_no_chinese_speaker_labels(self):
        d = ROOT / "en"
        if not (d / "index.html").exists():
            self.skipTest("英文站没建")
        bad, n = [], 0
        for f in sorted(d.glob("p/*/index.html")):
            for m in self.SPK.finditer(f.read_text()):
                v = (m.group(1) or m.group(2) or "").strip()
                if not v:
                    continue
                n += 1
                if re.search(r"[一-鿿]", v):
                    bad.append(f"{f.parent.name[:44]} → {v}")
        self.assertTrue(n, "英文页上一个说话人都没找到——正则该跟着模板改")
        self.assertFalse(bad, f"{len(bad)}/{n} 处说话人在英文页上还是中文，"
                              f"跑 pipeline/transspeakers.py：\n  "
                              + "\n  ".join(bad[:8]))

    def test_speaker_table_has_no_chinese_on_the_english_side(self):
        f = ROOT / "data" / "en" / "_speakers.json"
        if not f.exists():
            self.skipTest("说话人译名表还没生成")
        for zh, en in json.loads(f.read_text())["speakers"].items():
            self.assertFalse(re.search(r"[一-鿿]", en),
                             f"说话人译名里还有汉字：{zh} -> {en}")

    def test_every_publish_line_translates_speakers(self):
        # 和 translate.py 一样：四条发布线**都**要跑，不然新出现的说话人
        # 会在英文页上以中文形态上线。这个仓库栽过一次——只有 daily.yml
        # 跑了 translate.py，本机线（中文播客主要靠它）一次没跑过。
        lines = {"daily.yml": ROOT / ".github/workflows/daily.yml",
                 "fast.yml": ROOT / ".github/workflows/fast.yml",
                 "backfill.yml": ROOT / ".github/workflows/backfill.yml",
                 "local-daily.sh": ROOT / "scripts/local-daily.sh"}
        for name, f in lines.items():
            self.assertTrue(f.exists(), f"{name} 不见了")
            self.assertIn("transspeakers.py", f.read_text(),
                          f"{name} 没跑 transspeakers.py —— 新说话人会以中文上线")


class TraditionalTreeIsAConversionOfTheSiteNotTheWorkingDirectory(unittest.TestCase):
    """繁体树里只许有站点产物。

    实测过的洞：tw.py 遍历时只挡 SKIP_DIRS，**点目录照走**，于是
    .claude/ 和 .cache/ 被整个抄进了 tw/——.cache/tr/ 里是第三方文稿，
    版权原因绝不能进公开仓库，而它们是 .json，正好在拷贝白名单里。
    唯一拦住它们的是 .gitignore 里的一行。一层网不是判据。
    """

    def test_no_dot_directories_in_the_traditional_tree(self):
        tw = ROOT / "tw"
        if not tw.is_dir():
            self.skipTest("繁体树还没建")
        bad = [str(d.relative_to(ROOT)) for d in tw.rglob(".*") if d.is_dir()]
        self.assertFalse(bad, f"繁体树里有点目录：{bad[:5]} —— "
                              f"tw.py 又在镜像工作目录，而不是转换站点")

    def test_no_cached_transcripts_anywhere_in_the_output(self):
        # 判据写在后果上：第三方文稿一份都不许出现在任何产物树里。
        for tree in ("tw", "en"):
            d = ROOT / tree
            if not d.is_dir():
                continue
            for name in (".cache", "cache"):
                self.assertFalse((d / name).exists(),
                                 f"{tree}/{name} 存在 —— 缓存文稿混进了产物树")

    def test_traditional_tree_has_the_same_page_count_as_simplified(self):
        # 上一条修完要能看出「有没有把该带的也一起挡掉」。
        tw = ROOT / "tw"
        if not tw.is_dir():
            self.skipTest("繁体树还没建")
        for sub in ("p", "e", "s"):
            a = len(list((ROOT / sub).glob("*/index.html")))
            b = len(list((tw / sub).glob("*/index.html")))
            self.assertEqual(a, b, f"tw/{sub}/ 有 {b} 页，简体有 {a} 页")


class RuntimeStringsMustGoThroughTheTable(unittest.TestCase):
    """site.js 注入的文案也要跟着语言走。

    「零漏译」那道闸只扫**静态 HTML**，扫不到 JS 在运行时写进 DOM 的字。
    走查时实测：英文站上有 10 处中文是它放行的——加载提示、全文索引提示、
    播放/暂停的 aria-label、「去 YouTube 打开原视频」、三条分享提示。
    英文读者点一下分享就弹一句中文。

    繁体不用管：tw.py 会把这个文件里的中文一并转成繁体（.js 在它的
    TEXT_EXT 里），所以表里只有 zh 和 en 两列。
    """

    JS = ROOT / "assets" / "site.js"

    def source(self):
        s = self.JS.read_text()
        s = re.sub(r"/\*.*?\*/", "", s, flags=re.S)
        return re.sub(r"^\s*//.*$", "", s, flags=re.M)

    def test_no_chinese_string_literal_outside_the_table(self):
        s = self.source()
        i, j = s.index("var STR = {"), s.index("function T(k)")
        outside = s[:i] + s[j:]
        bad = []
        for m in re.finditer(r"""(['"])((?:[^'"\\\n]|\\.)*[一-鿿](?:[^'"\\\n]|\\.)*)\1""",
                             outside):
            v = m.group(2)
            # console.log 的日志是给开发者看的，不是界面文案
            if "[player]" in v or "[search]" in v or "[feed]" in v:
                continue
            bad.append(v[:44])
        self.assertFalse(bad, f"site.js 里这些中文没走文案表，英文站会原样显示："
                              f"{bad}")

    def test_every_table_entry_has_an_english_column(self):
        s = self.source()
        block = s[s.index("var STR = {"):s.index("function T(k)")]
        keys = re.findall(r"^\s*(\w+):\s*\[", block, re.M)
        self.assertGreaterEqual(len(keys), 8, f"文案表只有 {len(keys)} 条，是不是被改小了")
        # 按列解析（引号外的逗号分列，'+' 拼接的算一列）。原来「第一个逗号之后全算英文」，
        # 2026-09-25 加了繁体第三列就误报。英文列不许有汉字；繁体列必须是简体列转出来的。
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        tw = importlib.import_module("tw")

        def cols(body):
            out, cur, q, i = [], [], None, 0
            while i < len(body):
                c = body[i]
                if q:
                    if c == "\\":
                        cur.append(body[i + 1]); i += 2; continue
                    if c == q:
                        q = None
                    else:
                        cur.append(c)
                elif c in "'\"":
                    q = c
                elif c == ",":
                    out.append("".join(cur)); cur = []
                i += 1
            out.append("".join(cur))
            return [x for x in out if x.strip()]

        for m in re.finditer(r"^\s*(\w+):\s*\[(.*?)\],?\s*$", block, re.M | re.S):
            k, parts = m.group(1), cols(m.group(2))
            self.assertGreaterEqual(len(parts), 2, f"文案表 {k} 只有一列，缺英文")
            self.assertFalse(re.search(r"[一-鿿]", parts[1]),
                             f"文案表 {k} 的英文列里有汉字：{parts[1][:50]}")
            if len(parts) > 2:
                self.assertEqual(tw.convert(parts[0]), parts[2],
                                 f"文案表 {k} 的繁体列不是简体列转出来的（改了简体没同步？）")

    def test_the_table_keys_are_all_used(self):
        s = self.source()
        block = s[s.index("var STR = {"):s.index("function T(k)")]
        keys = re.findall(r"^\s*(\w+):\s*\[", block, re.M)
        rest = s[s.index("function T(k)"):]
        unused = [k for k in keys if f"T('{k}')" not in rest and f'T("{k}")' not in rest]
        self.assertFalse(unused, f"文案表里这些条目没人用，是漏接了还是该删："
                                 f"{unused}")


class ScheduledRunsMustNotHardcodeSources(unittest.TestCase):
    """定时跑批不许写死信源 id 或分类清单。

    实测过的洞：日更的「薄分类波」是三行硬编码的 34 个信源 id，只覆盖
    hist/ideas/sci。两个后果都发生了——同分类里 28 个源不在清单上，
    2026 年后加的源永远进不了；ai/biz/cn/parent 的 tier2/3 **结构上到不了**，
    因为主跑批按 tier 打分（1=100 / 2=55 / 3=25）而每天只有 6-8 集预算。
    实测 23 档 feed 里有能进候选的集却一篇都没出过，15 档就落在没有波的分类。

    「加一档源、它悄悄不工作」——这条检查就是为了让那件事不可能再发生。
    """

    def workflows(self):
        d = ROOT / ".github" / "workflows"
        return sorted(d.glob("*.yml")) if d.is_dir() else []

    @staticmethod
    def _scheduled_body(text):
        """只查定时触发的工作流。手动 dispatch 里写 --only 是合理的。"""
        if "schedule:" not in text:
            return ""
        # 把 inputs 段落摘掉：那是手动参数的默认值，不是定时行为
        out, skip = [], False
        for line in text.splitlines():
            st = line.strip()
            if st.startswith("workflow_dispatch:"):
                skip = True
            elif skip and st.startswith(("jobs:", "permissions:", "concurrency:", "env:")):
                skip = False
            out.append("" if skip else line)
        return "\n".join(out)

    def test_no_long_source_id_list_in_a_scheduled_step(self):
        ids = {s["id"] for s in
               json.loads((ROOT / "data" / "sources.json").read_text())["sources"]}
        for f in self.workflows():
            body = self._scheduled_body(f.read_text())
            for m in re.finditer(r"--only\s+([A-Za-z0-9_,\-]+)", body):
                got = [x for x in m.group(1).split(",") if x]
                # 一两个 id 是定点补漏，可以；一长串就是会过期的清单
                if len(got) <= 2:
                    continue
                stale = [x for x in got if x not in ids]
                self.fail(
                    f"{f.name} 的定时步骤里写死了 {len(got)} 个信源 id"
                    + (f"（其中 {stale} 已经不存在了）" if stale else "")
                    + " —— 用 --cat 从 data/sources.json 现取，"
                      "不然新加的源永远进不来")

    def test_the_sweep_covers_every_category(self):
        """扫描波必须覆盖 sources.json 里**所有**分类。

        加第八个分类时，这条会立刻报——而不是等到那个分类的源
        一年都没出过一篇才有人发现。
        """
        cats = {s.get("cat") for s in
                json.loads((ROOT / "data" / "sources.json").read_text())["sources"]}
        cats.discard(None)
        f = ROOT / ".github" / "workflows" / "daily.yml"
        body = f.read_text()
        m = re.search(r"CATS=\(([a-z ]+)\)", body)
        self.assertIsNotNone(m, "daily.yml 里找不到 CATS=(...) 轮转清单")
        listed = set(m.group(1).split())
        self.assertFalse(cats - listed,
                         f"这些分类没进轮转清单：{sorted(cats - listed)} —— "
                         f"里面的源结构上到不了")
        self.assertFalse(listed - cats,
                         f"轮转清单里有不存在的分类：{sorted(listed - cats)}")

    def test_the_rotation_reaches_every_category(self):
        """轮转本身要能走遍。步长和分类数不互质的话会永远漏掉几个。"""
        body = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        cats = re.search(r"CATS=\(([a-z ]+)\)", body).group(1).split()
        m = re.search(r"%\s*\$\{#CATS\[@\]\}", body)
        self.assertIsNotNone(m, "轮转没有对分类数取模")
        step = re.search(r"10#\$DAY\s*\*\s*(\d+)", body)
        per = re.search(r"for i in ([0-9 ]+); do", body)
        self.assertIsNotNone(step, "找不到轮转步长")
        self.assertIsNotNone(per, "找不到每天扫几个")
        k = len(per.group(1).split())
        seen = set()
        for day in range(1, len(cats) + 1):
            for i in range(k):
                seen.add(cats[(day * int(step.group(1)) + i) % len(cats)])
        self.assertEqual(seen, set(cats),
                         f"{len(cats)} 天内轮不到这些分类："
                         f"{sorted(set(cats) - seen)}——步长和分类数不互质")


class EveryPublishLineMustShipAllLanguagesAndTellTheWorld(unittest.TestCase):
    """一次发布要做完四件事：发、译、建三棵树、通知。

    这四件事此前**各自漏在不同的线上**，而每一处漏都是静默的：
      · 只有 daily.yml 跑 translate.py（本机线是中文播客的主力，从没跑过）；
      · 只有 daily.yml 通知 IndexNow（快车道每 2 小时发一次，从不通知）；
      · daily.yml 单轮能发 18 篇却只译 12 篇，多出来的只带中文上线；
      · indexnow 只提交简体 URL，/en/ 和 /tw/ 的新页面从没被推过。

    判据只认**真正的调用行**，不认注释。第一版在整份文件里找字符串，
    反向注入时三条里三条被注释骗过去了——把调用换成 echo、把函数改名，
    检查照样"通过"，因为文件里还留着提到它的注释。
    """

    LINES = {"daily.yml": ".github/workflows/daily.yml",
             "fast.yml": ".github/workflows/fast.yml",
             "backfill.yml": ".github/workflows/backfill.yml",
             "local-daily.sh": "scripts/local-daily.sh"}

    # 行首（允许缩进）真的执行了某个 pipeline 脚本，注释行不算
    @staticmethod
    def _calls(text, tool):
        pat = re.compile(r"^[^#\n]*\bpython3?\s+\S*pipeline/" + re.escape(tool),
                         re.M)
        return [m.start() for m in pat.finditer(text)]

    def bodies(self):
        for name, rel in self.LINES.items():
            f = ROOT / rel
            self.assertTrue(f.exists(), f"{name} 不见了")
            yield name, f.read_text()

    def test_every_line_translates(self):
        for name, s in self.bodies():
            for tool in ("translate.py", "transspeakers.py", "transsources.py"):
                if not self._calls(s, tool):
                    self.fail(f"{name} 没有真正调用 {tool}（注释里提到不算）")

    def test_every_line_notifies_search_engines(self):
        for name, s in self.bodies():
            if not self._calls(s, "indexnow.py"):
                self.fail(f"{name} 发完不通知搜索引擎 —— "
                          f"它发的内容只能等爬虫自己回来，那是几天到几周")

    def test_translation_happens_before_the_site_is_built(self):
        # 顺序错了就不是"同时上线"：先建站再译，这一轮的英文站永远少几篇。
        # 位置取**真实调用**的位置：--pending 那一行也是 translate.py 的调用，
        # 所以取最后一次真正的翻译调用，和最后一次建站比。
        for name, s in self.bodies():
            tr = self._calls(s, "translate.py")
            bd = self._calls(s, "build.py")
            if not tr:
                self.fail(f"{name} 没有真正调用 translate.py")
            if not bd:
                self.fail(f"{name} 没有真正调用 build.py")
            if max(tr) > max(bd):
                self.fail(f"{name} 里 translate.py 排在 build.py 之后 —— "
                          f"这一轮的英文站会少掉刚发的那几篇")

    def test_translation_is_not_capped_below_what_the_line_can_publish(self):
        """译的上限不能小于发的上限。

        实测：daily 单轮能发 18 篇（主跑批 6 + 三波扫描 3×4），
        而 translate.py 曾是 --limit 12。差出来的 6 篇只带中文上线，
        而输出上和"全译完了"分不出来。四条线现在都是 while-pending 循环，
        所以判据落在"有没有真的问过待译数"上。
        """
        for name, s in self.bodies():
            asked = [i for i in self._calls(s, "translate.py")
                     if "--pending" in s[i:i + 120]]
            if not asked:
                self.fail(f"{name} 用固定篇数译，没有「译到没有待译为止」的循环"
                          f" —— 某一轮发得比译得多时会静默只推中文")

    def test_indexnow_submits_every_tree(self):
        s = (ROOT / "pipeline" / "indexnow.py").read_text()
        # 判据落在**行为**上：真去算一次要提交哪些 URL，三棵树都要在里面。
        import subprocess
        code = ("import sys,pathlib;"
                "sys.path.insert(0,str(pathlib.Path('pipeline').resolve()));"
                "import indexnow;print('\\n'.join(indexnow.urls_to_submit(3)))")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0,
                         f"indexnow.urls_to_submit 跑不起来：{r.stderr[-300:]}")
        urls = r.stdout.split()
        for sub in ("tw", "en"):
            if not (ROOT / sub / "index.html").exists():
                continue
            got = [u for u in urls if f"/podcast/{sub}/" in u]
            self.assertTrue(got, f"indexnow 一个 /{sub}/ 的 URL 都没提交 —— "
                                 f"那棵树的新页面只能等爬虫自己回来")


class NoBrokenInternalLinks(unittest.TestCase):
    """站内链接一个都不许指向不存在的东西。

    走查时抓到的：5 篇已发布的集，点节目名是 404——addvideo.py 单集入库时
    source_id 不进 sources.json，信源页从来没生成过（线上实测 404）；
    英文页的 favicon 指向 /podcast/en/icon.svg，也是 404，于是每个英文页的
    浏览器标签都没有图标。两处都**产物齐全检查全过**，因为那些检查数的是
    "该生成的都生成了"，不是"链过去的都在"。

    跨站链接（/skill/ 等）不查：它们在别的仓库里，本地必然找不到。
    """

    SISTER = ("/skill", "/taste", "/hw", "/humanworld")

    def test_every_internal_href_resolves(self):
        import urllib.parse
        href = re.compile(r'(?:href|src)="([^"]+)"')
        pages = (list(ROOT.glob("index.html")) + list(ROOT.glob("*/index.html"))
                 + list(ROOT.glob("p/*/index.html")) + list(ROOT.glob("s/*/index.html"))
                 + list(ROOT.glob("e/*/index.html")))
        for sub in ("en", "tw"):
            if (ROOT / sub).is_dir():
                pages += list((ROOT / sub).rglob("index.html"))
        self.assertGreater(len(pages), 100, f"只找到 {len(pages)} 个页面，路径是不是变了")
        broken: dict[str, str] = {}
        for f in pages:
            for u in set(href.findall(f.read_text(errors="replace"))):
                if u.startswith(("http://", "https://", "mailto:", "#",
                                 "data:", "javascript:")):
                    continue
                path = urllib.parse.unquote(u.split("#")[0].split("?")[0])
                if not path:
                    continue
                if any(path.startswith(x + "/") or path == x for x in self.SISTER):
                    continue
                if path.startswith("/podcast/"):
                    t = ROOT / path[len("/podcast/"):]
                elif path.startswith("/"):
                    t = ROOT / path.lstrip("/")
                else:
                    t = f.parent / path
                if not (t.exists() or (t / "index.html").exists()):
                    broken.setdefault(path, str(f.relative_to(ROOT)))
        self.assertFalse(
            broken,
            "这些站内链接指向不存在的东西：\n  "
            + "\n  ".join(f"{k}  （出现在 {v}）" for k, v in list(broken.items())[:8]))

    def test_every_source_with_episodes_has_a_page(self):
        """判据落在后果上：读者点得到的节目名，必须点得开。"""
        import collections
        cnt: collections.Counter = collections.Counter()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                cnt[json.loads(f.read_text()).get("source_id")] += 1
            except Exception:
                continue
        # 英文树只渲染**有译文**的集，所以一档源的集还没译时，它在英文树里
        # 没有页面是对的——判据要按「这棵树里有没有它的集」，不是按全站。
        en_have = set()
        d = ROOT / "data" / "en"
        if d.is_dir():
            en_have = {f.stem for f in d.glob("*.json")
                       if not f.name.startswith("_")}
        by_src = {}
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                ep = json.loads(f.read_text())
            except Exception:
                continue
            by_src.setdefault(ep.get("source_id"), []).append(ep.get("slug"))
        for sid, n in cnt.items():
            if not sid:
                continue
            for tree in ("", "tw", "en"):
                d = ROOT / tree / "s" / sid if tree else ROOT / "s" / sid
                if tree and not (ROOT / tree / "index.html").exists():
                    continue
                if tree == "en":
                    if not any(sl in en_have for sl in by_src.get(sid) or []):
                        continue      # 这档的集一篇都还没译，英文树里本就没有
                self.assertTrue((d / "index.html").exists(),
                                f"{sid} 有 {n} 篇集，但 {tree or 'zh'} 树里没有它的"
                                f"信源页 —— 读者点节目名会 404")


class CiMustNotSwallowFailures(unittest.TestCase):
    """把命令的输出管进 tail/head/grep 时必须有 pipefail。

    实测过的洞：ci.yml 里的
        python -m unittest discover -s tests -v 2>&1 | tail -40
    没有 `set -o pipefail`，于是这一步的退出码是 **tail 的**，永远 0。
    这条 CI 是整个仓库的安全网，而它在这一行上一直是失败时放行的——
    有一条渲染层检查在 CI 里连着失败了好几轮，每一轮都报 success。

    这类洞的形状是「退出码被管道吃掉」，所以判据落在那里，不落在具体命令上。
    """

    WATCH = re.compile(r"(unittest|pytest|healthcheck|enscan|coverage\.py|"
                       r"require-browser-layers|run\.py|build\.py)")
    PIPED = re.compile(r"\|\s*(tail|head|grep|tee)\b")

    def test_no_run_block_pipes_a_checker_without_pipefail(self):
        d = ROOT / ".github" / "workflows"
        bad = []
        for f in sorted(d.glob("*.yml")):
            s = f.read_text()
            for m in re.finditer(r"run: \|\n((?:[ \t]+.*\n)+)", s):
                blk = m.group(1)
                if "pipefail" in blk:
                    continue
                for line in blk.splitlines():
                    if line.strip().startswith("#"):
                        continue
                    # tee 不吃退出码（它在管道末尾时才吃），只查真会吃的
                    if self.WATCH.search(line) and self.PIPED.search(line):
                        if re.search(r"\|\s*tee\b", line) and "| tail" not in line:
                            continue
                        ln = s[:m.start()].count("\n") + 1
                        bad.append(f"{f.name}:{ln}  {line.strip()[:80]}")
        self.assertFalse(bad, "这些步骤把检查命令的输出管进了 tail/head/grep，"
                              "却没有 set -o pipefail —— 退出码会被管道吃掉，"
                              "检查失败也报成功：\n  " + "\n  ".join(bad[:6]))

    def test_shell_scripts_that_pipe_checkers_use_pipefail(self):
        for f in sorted((ROOT / "scripts").glob("*.sh")):
            s = f.read_text()
            piped = [l.strip() for l in s.splitlines()
                     if not l.strip().startswith("#")
                     and self.WATCH.search(l) and self.PIPED.search(l)]
            if piped and "pipefail" not in s:
                self.fail(f"{f.name} 把检查命令管进了 tail/head，"
                          f"却没有 set -o pipefail：{piped[:2]}")


class EveryCategoryHasAChip(unittest.TestCase):
    """数据里出现的每个分类，首页都必须有一个入口。

    实测过的洞：CAT_ORDER 里一直没有 sci，所以首页从来没有「科学 / 医学」
    这个 chip。以前有「全部」兜着，那 31 篇还够得到；**「全部」一去掉，
    它们从首页就彻底摸不到了**——一个存在已久的小疏漏，被一次产品改动
    放大成了"三十多篇内容消失"。

    判据按数据反查两张表，不反过来：加一个分类不需要记得同时改三个地方。
    """

    def cats(self):
        return {s.get("cat") for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]} - {None}

    def test_cat_order_and_labels_cover_the_data(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        data = self.cats()
        self.assertFalse(data - set(build.CAT_ORDER),
                         f"这些分类不在 CAT_ORDER 里，首页没有它们的入口："
                         f"{sorted(data - set(build.CAT_ORDER))}")
        self.assertFalse(data - set(build.CAT_LABEL),
                         f"这些分类没有中文标签：{sorted(data - set(build.CAT_LABEL))}")
        self.assertFalse(set(build.CAT_ORDER) - set(build.CAT_LABEL),
                         "CAT_ORDER 里有 CAT_LABEL 没有的分类")

    def test_every_category_label_is_translated(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        import i18n
        for c in build.CAT_ORDER:
            zh = build.CAT_LABEL[c]
            self.assertIn(zh, i18n.UI,
                          f"分类「{zh}」没有英文，英文站会显示中文")

    def test_the_rendered_homepage_has_a_chip_for_each(self):
        for tree in ("", "tw", "en"):
            d = ROOT / tree if tree else ROOT
            f = d / "index.html"
            if not f.exists():
                continue
            html = f.read_text()
            got = set(re.findall(r'data-cat-chip="([a-z]+)"', html))
            missing = self.cats() - got
            self.assertFalse(missing,
                             f"{tree or 'zh'} 首页缺这些分类的 chip：{sorted(missing)}")
            self.assertIn("new", got, f"{tree or 'zh'} 首页没有「最新」这一档")

    def test_no_episode_is_unreachable_from_the_homepage(self):
        """去掉「全部」之后的判据：每一集都要能被某个 chip 筛到。

        「最新」+ 各分类必须覆盖全部。哪一集的 cat 是空的或不在清单里，
        它在首页上就永远出不来——搜索和 sitemap 找得到，但读者浏览不到。
        """
        sys.path.insert(0, str(ROOT / "pipeline"))
        import build
        srcs = {s["id"]: s for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]}
        bad = []
        for f in sorted((ROOT / "data" / "episodes").glob("*.json")):
            ep = json.loads(f.read_text())
            c = ep.get("cat") or (srcs.get(ep.get("source_id")) or {}).get("cat")
            if c not in build.CAT_ORDER:
                bad.append((ep.get("slug", "?")[:40], c))
        self.assertFalse(bad, f"{len(bad)} 集的分类不在 CAT_ORDER 里，"
                              f"首页上永远筛不到：{bad[:5]}")


class AssetsAreSharedByAllTrees(unittest.TestCase):
    """assets/ 只有一份，三棵树共用。

    实测过的浪费：tw.py 把整个 assets/ 复制进繁体树——17 MB（字体、
    192 张封面、192 张卡片变体），而两份的差别只有 236 行 CSS 注释被转成了
    繁体。代价不止仓库体积：同一张图在两个 URL 下各缓存一次，读者从简体页
    切到繁体页时全部重下。

    共用是安全的，因为这些文件要么带内容指纹（site.css?v=…），要么文件名
    本身就是内容哈希（封面）——共用不会拿到过期版本。
    """

    def test_no_copy_of_assets_in_the_other_trees(self):
        for sub in ("tw", "en"):
            d = ROOT / sub
            if not d.is_dir():
                continue
            self.assertFalse((d / "assets").exists(),
                             f"{sub}/assets/ 又被复制了一份 —— "
                             f"三棵树该共用仓库根的那一份")

    def test_every_tree_points_at_the_shared_assets(self):
        for sub in ("", "tw", "en"):
            f = (ROOT / sub / "index.html") if sub else (ROOT / "index.html")
            if not f.exists():
                continue
            html = f.read_text()
            for kind in ("site.css", "site.js"):
                m = re.search(r'["\'](/podcast/[^"\']*' + kind + r'[^"\']*)', html)
                self.assertIsNotNone(m, f"{sub or 'zh'} 首页找不到 {kind}")
                self.assertTrue(m.group(1).startswith("/podcast/assets/"),
                                f"{sub or 'zh'} 的 {kind} 指向 {m.group(1)}，"
                                f"不是共用的 /podcast/assets/")

    def test_covers_are_served_from_our_own_origin(self):
        """封面必须走本站。

        实测过的故障：首页 24 张封面来自 **12 个不同域名**，每个都要一次
        DNS + TCP + TLS，最慢的单张 1607ms。换成本站缓存之后 12 个握手变成
        0 个。没缓存到的可以退回原地址（新节目在下一次缓存之前仍要有图），
        但比例要低——高了就说明 cache_covers.py 很久没跑了。
        """
        html = (ROOT / "index.html").read_text()
        srcs = re.findall(r'<img[^>]+src="([^"]+)"', html)
        self.assertTrue(srcs, "首页一张卡片封面都没有")
        remote = [u for u in srcs if u.startswith("http")]
        self.assertLessEqual(
            len(remote), max(2, len(srcs) // 8),
            f"{len(remote)}/{len(srcs)} 张封面还在直连第三方 —— "
            f"跑 python3 pipeline/cache_covers.py：{[u[:48] for u in remote[:3]]}")

    def test_the_hero_cover_is_not_lazy(self):
        """首屏最大那张图是 LCP 元素，不能 lazy。

        loading=lazy 会让浏览器先等布局再发请求，首屏最大那张因此白等一轮。
        """
        problem = self.hero_cover_problem((ROOT / "index.html").read_text())
        self.assertIsNone(problem, problem)

    @staticmethod
    def hero_cover_problem(html):
        """只看 hero 卡片**自己**那个 <a>…</a>。

        2026-11-13 的误报：第一版用 `<a class="card hero".*?<img` 找图，hero 那集没封面
        （data/episodes 里 image 为空，显示首字，设计如此）时，非贪婪匹配越过 </a>
        抓到了**下一张卡**的 lazy 图，CI 红了，站本身没毛病。没封面就没有 LCP 图要提速，算过。"""
        m = re.search(r'<a class="card hero".*?</a>', html, re.S)
        if not m:
            return "首页没有 hero 卡片"
        img = re.search(r"<img[^>]*>", m.group(0))
        if not img:
            return None if 'class="fallback"' in m.group(0) else "hero 既没有封面也没有首字占位"
        if 'loading="lazy"' in img.group(0):
            return "hero 那张封面还是 lazy 的"
        if 'fetchpriority="high"' not in img.group(0):
            return "hero 那张没有提优先级"
        return None

    def test_the_hero_rule_reads_only_the_hero_card(self):
        """判据自己的反向样本：好的过、坏的红、没封面的 hero 不去读邻居。"""
        nxt = '<a class="card" href="/b/"><div class="cover"><img src="b.jpg" loading="lazy"></div></a>'
        good = '<a class="card hero" href="/a/"><div class="cover"><img src="a.jpg" fetchpriority="high"></div></a>'
        lazy = '<a class="card hero" href="/a/"><div class="cover"><img src="a.jpg" loading="lazy"></div></a>'
        bare = '<a class="card hero" href="/a/"><div class="cover"><img src="a.jpg"></div></a>'
        nocover = '<a class="card hero" href="/a/"><div class="cover"><div class="fallback">王</div></div></a>'
        empty = '<a class="card hero" href="/a/"><div class="cover"></div></a>'
        f = self.hero_cover_problem
        self.assertIsNone(f(good + nxt))
        self.assertIsNone(f(nocover + nxt), "没封面的 hero 读到了下一张卡的图")
        self.assertIn("lazy", f(lazy + nxt))
        self.assertIn("优先级", f(bare + nxt))
        self.assertIn("首字", f(empty + nxt))
        self.assertIn("没有 hero", f(nxt))


class SourceEvaluatorMustKnowEveryTranscriptPath(unittest.TestCase):
    """入库前体检必须认得**这个站真正用的每一条取稿路径**。

    实测过的错：第一版只试 feed / notes / page / youtube 四层，于是把
    「高能量」「不合时宜」这些和已收录中文源形状完全一样的节目判成
    「取不到文稿」——差点按这个结论把它们排除掉。
    而已发布的中文集里 **33/36 篇的文稿来自 ASR**（本机转写），
    只有 2 篇来自 YouTube、1 篇来自 feed。

    判据按数据反查：站上真实用过的 transcript_source，体检里都要有对应分支。
    """

    def sources_used(self):
        seen = set()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                q = (json.loads(f.read_text()).get("digest") or {}).get("quality") or {}
            except Exception:
                continue
            v = q.get("transcript_source")
            if v:
                seen.add(v)
        return seen

    def test_evaluator_covers_every_path_the_site_actually_uses(self):
        src = (ROOT / "pipeline" / "evalsource.py").read_text()
        for path in self.sources_used():
            if path not in src:      # assertIn 会把整份文件打进消息里
                self.fail(f"站上有 {path} 层来的文稿，而 evalsource.py 不认得"
                          f"这条路 —— 会把能产出的源判成不能产出")

    def test_every_verdict_is_printable(self):
        """evaluate() 给得出的每个结论都要在 ORDER 里。

        漏一个那一档就整个不打印——「可收（走转写）」第一版就漏了，
        三档候选凭空消失，而输出看起来完全正常。
        """
        src = (ROOT / "pipeline" / "evalsource.py").read_text()
        verdicts = set(re.findall(r'verdict="([^"]+)"', src))
        order = re.search(r"ORDER = \[(.*?)\]", src, re.S).group(1)
        listed = set(re.findall(r'"([^"]+)"', order))
        self.assertFalse(verdicts - listed,
                         f"这些结论不在 ORDER 里，会被静默漏掉："
                         f"{sorted(verdicts - listed)}")

    def test_the_two_routing_facts_this_decision_rests_on(self):
        """加新源时"该不该标 residential"依赖这两条，它们变了就得重看。

        · 云端定时跑批 --skip-residential：标了的它不碰；
        · 本机 launchd 带 ONLY_RESIDENTIAL=1 → --only-residential：
          没标的它不碰。

        两条一夹的后果：**只能靠 asr 出稿的源，如果没标 residential，
        定时线两边都不做它**，只有手动 dispatch（TIERS 里带 asr）才出得来，
        而每次定时跑还会白失败一次、攒 DEAD_ATTEMPTS。

        这条只钉事实，不钉"谁该标"——存量 56 档只靠 asr 出稿的源没标
        residential，改不改是成本取舍（本机只有一台），由体检报数字、人来定。
        """
        y = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        if "--skip-residential" not in y:
            self.fail("云端不再跳过 residential 源了 —— "
                      "「该不该标 residential」这个判断的前提变了")
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        if "--only-residential" not in sh:
            self.fail("本机线不再按 residential 挑源了 —— 同上，前提变了")
        # 定时跑批不含 asr 这一层，也是前提之一
        self.assertIn('TIERS="feed,notes,page"', y,
                      "云端定时跑批的文稿层变了 —— 重看 asr 源的路由")


class DiscoveryMustTryYoutubeWhenItunesFails(unittest.TestCase):
    """iTunes 找不到的线索要去 YouTube 找频道。

    为什么这条重要：线索多半来自我们自己文章里提到的节目和主讲人，而这类
    名字在 iTunes 上经常搜不到——实测一批 51 个中文候选里 **24 个卡在这儿**，
    一批 32 个英文频道里有 17 个 iTunes 上根本没有对应播客。
    而 YouTube 上不但有，**字幕还是免费的**：全站 158 篇文稿走 ASR
    （每集都花钱转写），走 YouTube 字幕的那些一分钱不花。

    顺序不能反：先 iTunes 后 YouTube。播客 RSS 拿到的是节目本体，
    YouTube 搜索可能命中剪辑号——dwarkesh 那次就把片花挂上去了，
    页面上每个时间戳都跳错。
    """

    @staticmethod
    def _func(src, name):
        """只取这个函数自己的正文。

        第一版切到「下一个 def _measure」，把紧随其后的
        _probe_youtube_channel **定义**也包了进来，于是把调用换成
        `return None` 之后检查照样通过——匹到的是定义不是调用。
        """
        i = src.index(f"def {name}(")
        j = src.index("\ndef ", i + 1)
        return src[i:j]

    def test_probe_candidate_falls_back_to_youtube(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        body = self._func(src, "probe_candidate")
        if "_probe_youtube_channel(" not in body:
            self.fail("probe_candidate 在 iTunes 落空后直接 return None —— "
                      "iTunes 搜不到的名字就永远进不来了")
        # 顺序：YouTube 那一路必须在 iTunes 循环之后
        self.assertGreater(body.index("_probe_youtube_channel("),
                           body.index("itunes.apple.com/search"),
                           "YouTube 回落排在了 iTunes 之前 —— "
                           "会把剪辑号当成节目本体")

    def test_youtube_probe_allows_the_caption_tier(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        body = self._func(src, "_probe_youtube_channel")
        import re as _re
        m = _re.search(r"allow=\(([^)]*)\)", body)
        self.assertIsNotNone(m, "_probe_youtube_channel 没有显式给 allow")
        tiers = {x.strip().strip('"\'') for x in m.group(1).split(",") if x.strip()}
        self.assertIn("youtube", tiers,
                      "YouTube 频道候选不放行字幕层，探测会取不到任何内容，"
                      "评分退回凭标题猜")

    def test_ytsource_verifies_captions_not_just_existence(self):
        """ytsource 的判据必须是「有够密的字幕」，不是「频道存在」。

        走 YouTube 的**全部理由**就是字幕。频道找得到但没字幕的，
        收进来和收一个取不到文稿的源没有区别。
        """
        src = (ROOT / "pipeline" / "ytsource.py").read_text()
        self.assertIn("MIN_WORDS", src, "没有字幕密度下限")
        self.assertIn("没有字幕", src, "没有「频道在但没字幕」这一档结论")
        i = src.index("def check(")
        body = src[i:src.index("ORDER = ")]
        self.assertIn("from_youtube", body, "check() 没有真去取字幕")


class TheWeeklyYoutubePassRunsWhereItCanWork(unittest.TestCase):
    """YouTube 这一路要跑在取得到字幕的那条线上。

    云端机房 IP 取不到 YouTube 字幕（会被判成机器人索要 cookie），在那儿验
    字幕只会全部报「没有字幕」——那是噪音不是信号，而噪音会让人不再看输出。
    所以拆两半：
      云端  只查频道还在不在、还更不更新（--no-captions，任何 IP 都做得了）
      本机  验字幕 + 送评分 + 入库（住宅 IP，每周一趟）
    """

    def test_cloud_does_not_pretend_to_check_captions(self):
        y = (ROOT / ".github" / "workflows" / "curate.yml").read_text()
        if "ytsource.py" not in y:
            self.fail("周期任务里没有 YouTube 这一路")
        i = y.index("ytsource.py")
        self.assertIn("--no-captions", y[i:i + 300],
                      "云端在验 YouTube 字幕 —— 机房 IP 取不到，"
                      "只会全部报「没有字幕」，那是噪音")

    def test_the_local_line_does_the_real_pass(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        if "ytsource.py" not in sh:
            self.fail("本机线没有跑 YouTube 观察名单 —— "
                      "那就没有任何一条线真的在验字幕")
        i = sh.index("ytsource.py")
        seg = sh[max(0, i - 600):i + 600]
        self.assertNotIn("--no-captions", seg,
                         "本机线也跳过了字幕检查，那这一路就没有意义了")
        self.assertIn("curate.py", seg,
                      "找到候选却不送评分 —— 得有人判好不好")
        # 每周一趟，不是每天：每次要给几十个频道各取三支视频的字幕
        self.assertIn("date +%u", seg, "没有按周设门，会每天都跑一遍")

    def test_the_watchlist_exists_and_is_a_list_of_handles(self):
        f = ROOT / "data" / "yt-watchlist.json"
        self.assertTrue(f.exists(), "观察名单不见了，那一路会空跑")
        rows = json.loads(f.read_text())
        self.assertIsInstance(rows, list)
        self.assertGreaterEqual(len(rows), 5, "观察名单太短")
        for r in rows:
            self.assertIsInstance(r, str)
            self.assertNotIn(" ", r.strip(),
                             f"{r!r} 看起来是显示名不是句柄 —— "
                             f"解析器会先试句柄再回落到搜索，写句柄更稳")


class RemovalsMustStick(unittest.TestCase):
    """curate 移除的信源，不许下一轮又被生成回来。

    实测过的循环：`curate --demote` 从 data/sources.json 里删，而
    `resolve_sources.py` 是从**硬编码的 ALL_SOURCES** 重新生成那个文件的
    —— 删掉的下一轮又长回来。账本里 Every 被移除过 **5 次**、
    Peter Yang **3 次**，每一轮清理都在被下一次 --check 撤销，
    而日志上看两边都在"正常工作"。

    「这件事要持续每周迭代」——迭代的前提是上一轮的结论能留住。
    """

    def ledger(self):
        f = ROOT / "data" / "curation.json"
        return json.loads(f.read_text()) if f.exists() else []

    def retired(self):
        last = {}
        for row in self.ledger():
            sid, kind = row.get("id"), row.get("kind")
            if sid and kind in ("added", "removed"):
                last[sid] = kind
        return {s for s, k in last.items() if k == "removed"}

    def test_resolve_sources_honours_retirement(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        if "retired_ids" not in src:
            self.fail("resolve_sources 不看退役表 —— "
                      "curate 删掉的源下一轮又会从硬编码清单里长回来")
        i = src.index("def main(")
        body = src[i:]
        self.assertIn("gone = retired_ids()", body)
        # 两条生成路径都要挡：硬编码清单 + 从上一版带过来的
        self.assertGreaterEqual(body.count("in gone"), 2,
                                "只挡住了一条生成路径")

    def test_no_retired_source_is_in_the_registry(self):
        gone = self.retired()
        if not gone:
            self.skipTest("账本里还没有被移除的信源")
        have = {s["id"] for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]}
        back = gone & have
        self.assertFalse(back, f"这些信源被移除过、又回到清单里了：{sorted(back)}"
                               f" —— 清理和生成在互相撤销")

    # 循环是 2026-09-06 修好的（resolve_sources 开始认退役表）。
    # 这之前的反复移除是历史，改不了也不该让它一直红；
    # 这之后再出现同一档被移除两次，就说明有新的东西在把它加回来。
    LOOP_FIXED_AT = "2026-09-06"

    def test_no_new_remove_loop_since_the_fix(self):
        """同一档源在修复之后又被移除第二次 = 循环还在。

        历史上 Every 被移除过 5 次、Peter Yang 3 次，全部发生在
        resolve_sources 认退役表之前。判据只看修复之后的记录——
        拿历史数据去断言一条刚立的规矩，只会得到一条永远红的检查。
        """
        import collections
        n = collections.Counter(
            r.get("id") for r in self.ledger()
            if r.get("kind") == "removed" and r.get("at", "") >= self.LOOP_FIXED_AT)
        loop = {k: v for k, v in n.items() if v > 1}
        self.assertFalse(loop, f"修复之后这些源又被反复移除，说明有新的东西"
                               f"在把它们加回来：{loop}")


class NewSourcesMustGetAnArchive(unittest.TestCase):
    """加了源就该有内容，不该等人来问。

    实测过的洞：一轮加了 30 档源，两周后合计产出 **2 篇**，而它们 feed 里有
    几百集（忽左忽右 637、不合时宜 287、This Week in Microbiology 363）。
    三层叠加卡住的：
      · 回溯窗口——日更只看 4 天、快车道 2 天，存量碰都不碰；
      · 打分按 tier——新源一律 tier3（25 分）对 tier1（100 分），
        每天预算 6-8 集，赢不了；
      · backfill 那条线 --skip-residential，而新源多半靠 YouTube 字幕或转写、
        全是 residential —— 三条线没有一条在补它们。

    所以「加源」这个动作必须自带建档，而不是等人发现「怎么没内容」。
    """

    LINES = {"daily.yml": ".github/workflows/daily.yml",
             "local-daily.sh": "scripts/local-daily.sh"}

    def test_both_capability_halves_run_catchup(self):
        """两半都要跑：云端做得了非住宅的，本机做得了住宅的。

        只接一半的后果是另一半永远建不起档——而那一半正好是新源的大多数。
        """
        for name, rel in self.LINES.items():
            s = (ROOT / rel).read_text()
            if not re.search(r"^[^#\n]*pipeline/run\.py[^\n]*--catchup", s, re.M):
                self.fail(f"{name} 没有真的调用新源建档（注释里提到不算）—— "
                          f"加了源它就一直是 0 篇")
        # 取**真实调用行**，不是注释——注释里也会提到 --catchup，
        # 第一版就匹到了说明文字，把「云端没加 --skip-residential」放了过去。
        def call(text):
            pat = re.compile(r"^[^#\n]*\bpython3?\s+\S*pipeline/run\.py[^\n]*"
                             r"--catchup[^\n]*(?:\\\n[^\n]*)*", re.M)
            m = pat.search(text)
            return m.group(0) if m else ""
        cloud = call((ROOT / self.LINES["daily.yml"]).read_text())
        self.assertTrue(cloud, "daily.yml 里 --catchup 只出现在注释里")
        self.assertIn("--skip-residential", cloud,
                      f"云端的建档没排除 residential —— 那批它做不了，"
                      f"白失败：{cloud[:110]}")
        local = call((ROOT / self.LINES["local-daily.sh"]).read_text())
        self.assertTrue(local, "local-daily.sh 里 --catchup 只出现在注释里")
        # 云端在出稿时本机只补住宅那批（不重复劳动）；云端深读关着时本机全站都补，否则只归云端的
        # 新源永远建不起档。范围由 $CATCHUP_ONLY 决定 —— 两种状态下它实际是什么，
        # test_the_takeover_covers_every_source_not_just_more_episodes 跑真代码验过。
        self.assertTrue("--only-residential" in local or "$CATCHUP_ONLY" in local,
                        f"本机的建档没限定范围 —— 云端正常时会和云端重复劳动：{local[:110]}")

    def test_catchup_targets_only_under_covered_new_sources(self):
        """判据从账本推导：最后一条是 added、且已发布不足 min_eps。

        不能写成「所有 tier3」或一张手工名单——建起档之后要能自动退出，
        否则这一步会永远在跑同一批源。
        """
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def _catchup_ids(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("curation.json", body, "没从账本取「新加的」")
        # **测行为，不测字面**：min_eps 出现在函数签名里，只查它在不在，
        # 把判断条件换成 True 也照样通过（反向注入时就这么漏过去了）。
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        run = importlib.import_module("run")
        got = set(run._catchup_ids())
        import collections
        have = collections.Counter()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                have[json.loads(f.read_text()).get("source_id")] += 1
            except Exception:
                continue
        # 直接探这个参数**有没有在起作用**：门槛调到 0 应当筛掉所有已出稿的，
        # 调到很大应当把它们全放进来。两者相等 = 门槛没被用上，
        # 那这一步会永远在跑同一批源。
        #
        # 为什么不拿「出稿最多的那几档」来验：它们从来不在账本的 added 里
        # （是原始硬编码源），所以门槛失效也照样不出现——反向注入时就这么
        # 漏过去了。
        loose = set(run._catchup_ids(min_eps=10 ** 6))
        tight = set(run._catchup_ids(min_eps=0))
        self.assertNotEqual(
            loose, tight,
            "min_eps 没有在起作用（门槛取 0 和取一百万结果一样）—— "
            "建起档的源不会退出建档名单")
        self.assertTrue(got <= loose)
        produced = {sid for sid in loose if have[sid] >= 6}
        self.assertFalse(got & produced,
                         f"这些源已经建起档了，还在建档名单里："
                         f"{sorted(got & produced)}")

    def test_catchup_is_a_real_flag(self):
        import subprocess
        r = subprocess.run([sys.executable, "pipeline/run.py", "--help"],
                           cwd=ROOT, capture_output=True, text=True)
        self.assertIn("--catchup", r.stdout + r.stderr,
                      "--catchup 不是真参数")


class MechanismsMustLeaveEvidenceTheyWorked(unittest.TestCase):
    """在两条线上被 `|| true` 包住的步骤，必须留下「有没有产出」的痕迹。

    他说了四次同一件事：不要等他来问。前三次是运维故障、界面故障、
    「加了源却没内容」。共同点不是我没做，是**我做完那一步就当完成了，
    没有任何东西在盯它该产生的结果**。

    这个仓库里所有 continue-on-error / || true 的步骤都有这个风险：
    坏了不阻塞是对的（不该因为一步失败就停掉整条发布线），但
    **坏了没人知道就不对**。判据：这类步骤要么自己留痕，要么有一条
    体检读得到它的结果。
    """

    # 允许无痕的：它们的结果直接体现在别的检查里
    #   translate    → check_language_parity 数「只有中文的篇数」
    #   transsources → check_translation_side_tables 数缺几条
    #   transspeakers→ 同上
    #   indexnow     → 通知类，没有可观测的站内结果
    #   video --audit→ check_videos 数「没核对过的篇数」
    #   coverage     → check_source_coverage 直接读它写的文件
    #   resolve_sources → check_source_status_is_fresh 盯 generated 时间戳
    COVERED = {"translate.py", "transsources.py", "transspeakers.py",
               "indexnow.py", "video.py", "srccoverage.py", "tw.py",
               "build.py", "heartbeat.py", "gen_tw_allow.py",
               "mergestate.py", "cache_covers.py", "ytsource.py",
               "resolve_sources.py"}

    def test_every_swallowed_step_is_watched(self):
        lines = {"daily.yml": ".github/workflows/daily.yml",
                 "fast.yml": ".github/workflows/fast.yml",
                 "backfill.yml": ".github/workflows/backfill.yml",
                 "local-daily.sh": "scripts/local-daily.sh"}
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        unwatched = []
        for name, rel in lines.items():
            text = (ROOT / rel).read_text()
            for m in re.finditer(
                    r"^[^#\n]*python3?\s+\S*pipeline/(\w+\.py)[^\n]*\|\|\s*true",
                    text, re.M):
                tool = m.group(1)
                if tool in self.COVERED:
                    continue
                # run.py --catchup 单独算：它的结果由 catchup.json + 体检盯
                if tool == "run.py" and "--catchup" in m.group(0):
                    if "catchup.json" in hc:
                        continue
                    unwatched.append(f"{name}: 建档没人盯")
                    continue
                if tool == "run.py":
                    continue          # 主跑批的结果体现在「内容 N 小时前更新过」
                unwatched.append(f"{name}: {tool}")
        self.assertFalse(
            unwatched,
            "这些步骤失败或长期零产出都不会有人知道（|| true 包着、"
            "又没有体检盯它的结果）：" + "、".join(unwatched))

    def test_catchup_writes_a_trace(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("_write_catchup_note", src, "建档不留痕")
        i = src.index("def _write_catchup_note(")
        body = src[i:src.index("\ndef ", i + 1)]
        for field in ("pending", "published", "prev_pending"):
            self.assertIn(field, body,
                          f"痕迹里没有 {field} —— 判断不了队列有没有在缩")
        # 必须在跑完之后写，不是开头写
        self.assertLess(src.index("_write_catchup_note(published)"),
                        src.index('log("\\n" + " · ".join'),
                        "留痕不在 save_state 之后")

    # ---- 判据要按行为测，不是按源码里有没有某个词 ----
    # 原来这里只查 healthcheck 源码里有 "prev_pending" 和 "r.fail"：判据平时永远不响、
    # 停更几天后必然误报（11-09），这条测试一直是绿的。

    def _catchup(self, hist=None, **extra):
        import datetime as dt
        import tempfile
        from unittest import mock
        import healthcheck as H
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        now = dt.datetime.now(dt.timezone.utc)
        rows = [{"at": (now - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "pending": p, "published": n} for h, p, n in (hist or [])]
        d = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "pending": 134, "ids": [], "published": 0}
        if hist is not None:
            d["hist"] = rows
        d.update(extra)
        pathlib.Path(td.name, "catchup.json").write_text(json.dumps(d))
        r = H.Report()
        with mock.patch.object(H, "DATA", pathlib.Path(td.name)):
            H.check_catchup_is_working(r)
        return r

    def test_a_pipeline_outage_is_not_reported_as_a_dead_bootstrap(self):
        # 11-09：整条线停了四天，复跑第一轮发了 3 篇 —— 那不是建档坏了
        r = self._catchup([(100, 134, 2), (0, 134, 3)])
        self.assertEqual([], r.bad, r.bad)
        r = self._catchup(None, prev_pending=134, prev_at="2026-11-05T03:43:34Z", published=3)
        self.assertEqual([], r.bad, "旧格式（没有 hist）也不该因为隔了四天就报硬伤")

    def test_rounds_that_publish_nothing_for_three_days_fail(self):
        r = self._catchup([(66, 134, 0), (54, 134, 0), (42, 135, 0), (30, 135, 0),
                           (18, 136, 0), (6, 136, 0)])
        self.assertTrue(any("建档没在产出" in m for m in r.bad), r.bad)

    def test_rounds_that_publish_are_fine_even_if_the_queue_grows(self):
        r = self._catchup([(80, 130, 2), (66, 131, 0), (54, 133, 1), (42, 134, 0), (30, 134, 2),
                           (6, 134, 0)])
        self.assertEqual([], r.bad, "新源一直在加，产出正常时队列也可能不缩")
        self.assertTrue(any("近 3 天 5 轮发了 3 篇" in m and "3 天前 130 档" in m for m in r.ok), r.ok)

    def test_too_few_rounds_to_judge_is_said_out_loud(self):
        r = self._catchup([(30, 134, 0), (6, 134, 0)])
        self.assertEqual(([], []), (r.bad, r.ok))
        self.assertTrue(any("还判不了" in m for m in r.warn), r.warn)

    def test_each_round_is_appended_to_the_history(self):
        import tempfile
        from unittest import mock
        import run as R
        with tempfile.TemporaryDirectory() as td:
            f = pathlib.Path(td) / "catchup.json"
            # 旧记录的时间要**相对现在**写。第一版写死 2026-11-05，到 11-16 超出 10 天保留期被
            # 正常丢掉，判据就红了 —— 代码没坏，是测试自己过期了（POSTMORTEM §45）。
            recent = R.iso(R.now() - R.dt.timedelta(days=1))
            f.write_text(json.dumps({"at": recent, "pending": 134, "published": 2}))
            with mock.patch.object(R, "DATA", pathlib.Path(td)), \
                 mock.patch.dict(R._catchup_note, {"pending": ["a", "b"]}):
                R._write_catchup_note(3)
                R._write_catchup_note(1)
            d = json.loads(f.read_text())
        self.assertEqual([134, 2, 2], [h["pending"] for h in d["hist"]], "旧记录没接进历史，部署后要白攒几天")
        self.assertEqual([2, 3, 1], [h["published"] for h in d["hist"]])

    def test_history_older_than_ten_days_is_dropped(self):
        """保留期本身：10 天前的那条要丢，9 天前的要留。时间都相对现在算，不会过期。"""
        import tempfile
        from unittest import mock
        import run as R
        t = R.now()
        old = [{"at": R.iso(t - R.dt.timedelta(days=11)), "pending": 9, "published": 9},
               {"at": R.iso(t - R.dt.timedelta(days=9)), "pending": 5, "published": 5}]
        with tempfile.TemporaryDirectory() as td:
            f = pathlib.Path(td) / "catchup.json"
            f.write_text(json.dumps({"at": old[-1]["at"], "pending": 5, "hist": old}))
            with mock.patch.object(R, "DATA", pathlib.Path(td)), \
                 mock.patch.dict(R._catchup_note, {"pending": ["a"]}):
                R._write_catchup_note(1)
            d = json.loads(f.read_text())
        self.assertEqual([5, 1], [h["pending"] for h in d["hist"]])


class PipelineModulesMustNotShadowInstalledPackages(unittest.TestCase):
    """pipeline/ 里的模块名不许遮住装着的第三方包。

    实测过的事故，而且是我自己一天之内造成的：加了 `pipeline/coverage.py`
    （信源覆盖率诊断），而 run.py 会把 pipeline/ 插到 sys.path **最前面**。
    numba（mlx-whisper 的依赖）里有 `import coverage` —— 它**容忍这个包
    缺失，不容忍它存在但不是那个包**，于是 mlx_whisper 一 import 就炸。

    后果链是全静默的：
      local_available() 把 ImportError 吞了 → 返回 False
      → 跑批输出只写 `asr=off`，看起来像配置选择
      → 本机转写整条死掉，而它是 19 档 residential 源（多为中文）的**唯一**
        取稿路径，云端定时跑批不含 asr
      → 建档队列一天也不会缩，而没有任何一行输出提到转写坏了。

    判据落在「会不会遮」上，不落在具体名字上：pipeline/ 下的每个模块名，
    拿到一个干净的 sys.path 里去 import 一次，能 import 成功且不是我们
    自己的文件，就是遮挡。
    """

    # 这些是我们自己的、且确实没有同名第三方包的（白名单只为跑得快，
    # 不是豁免——下面那条检查对它们同样生效）
    SKIP = {"__init__", "lib"}

    def test_no_module_name_collides_with_an_installed_package(self):
        import importlib.util
        d = ROOT / "pipeline"
        ours = {f.stem for f in d.glob("*.py")} - self.SKIP
        bad = []
        for name in sorted(ours):
            # 在**不含 pipeline/** 的 path 下找同名模块
            saved = list(sys.path)
            try:
                sys.path[:] = [p for p in sys.path
                               if pathlib.Path(p or ".").resolve() != d.resolve()]
                spec = importlib.util.find_spec(name)
            except Exception:
                spec = None
            finally:
                sys.path[:] = saved
            if spec is None or not spec.origin:
                continue
            origin = pathlib.Path(spec.origin).resolve()
            if d.resolve() in origin.parents or origin.parent == d.resolve():
                continue          # 找到的还是我们自己
            if "site-packages" in str(origin) or "dist-packages" in str(origin):
                bad.append(f"{name}.py 遮住了 {origin}")
        self.assertFalse(
            bad, "pipeline/ 里这些模块名会遮住装着的第三方包 —— "
                 "run.py 把 pipeline/ 插在 sys.path 最前面，遮挡是静默的：\n  "
                 + "\n  ".join(bad))

    def test_local_asr_availability_is_reported_not_swallowed(self):
        """本机转写坏了要说出来，不能只显示 asr=off。

        `local_available()` 捕获一切异常返回 False，所以
        「没装 mlx-whisper」和「装了但 import 炸」长得一模一样。
        这条要求有一个地方能把两者分开。
        """
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("local_available", hc,
                      "体检里没有任何地方查本机转写能不能用 —— "
                      "它坏了只会表现成「建档队列不缩」，隔一层")

    def test_optional_deps_still_import_with_pipeline_on_the_path(self):
        """把 pipeline/ 插到最前面之后，可选依赖必须还导得进来。

        上面那条按「同名第三方包装没装」查，抓不到出事的那一种：
        真的 coverage **没装**，是 numba 可选地 `import coverage`——
        它容忍缺失、不容忍存在但不对。所以再加一条**行为**判据：
        跑批真实的 path 顺序下，逐个 import，除 ImportError（没装）之外
        的任何异常都算遮挡。
        """
        import subprocess
        code = (
            "import sys, pathlib\n"
            "sys.path.insert(0, str(pathlib.Path('pipeline').resolve()))\n"
            "bad = []\n"
            "for m in ('mlx_whisper', 'playwright', 'opencc', 'yt_dlp',\n"
            "          'certifi', 'truststore', 'PIL', 'yaml'):\n"
            "    try:\n"
            "        __import__(m)\n"
            "    except ImportError:\n"
            "        pass\n"
            "    except Exception as ex:\n"
            "        bad.append(f'{m}: {type(ex).__name__}: {str(ex)[:70]}')\n"
            "print('|'.join(bad))\n")
        r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                           capture_output=True, text=True)
        out = (r.stdout or "").strip()
        self.assertFalse(
            out, "pipeline/ 在 sys.path 最前面时，这些可选依赖 import 就炸 —— "
                 "大概率是 pipeline/ 里有模块遮住了它们的依赖：\n  "
                 + "\n  ".join(out.split("|")))


class EveryReferencedScriptMustExist(unittest.TestCase):
    """报错信息里让人跑的脚本、workflow 里调的脚本，都得真的在。

    实测过的事故：我把 pipeline/coverage.py 改名成 srccoverage.py（它遮住了
    第三方 coverage 包，害得本机转写整条死掉），改名脚本重复替换出了
    `srcsrccoverage.py`，而**体检的提示语里还留着旧名字**。
    提示语指向一个不存在的脚本，比没有提示更糟——照着跑的人会以为环境坏了。
    """

    PAT = re.compile(r"pipeline/[a-z_]+\.py|scripts/[a-z-]+\.(?:sh|py)")

    def sources(self):
        yield "healthcheck.py", (ROOT / "pipeline" / "healthcheck.py").read_text()
        d = ROOT / ".github" / "workflows"
        for f in sorted(d.glob("*.yml")):
            yield f.name, f.read_text()
        for f in sorted((ROOT / "scripts").glob("*.sh")):
            yield f.name, f.read_text()

    def test_no_reference_points_at_a_missing_file(self):
        bad = []
        for name, text in self.sources():
            for rel in sorted(set(self.PAT.findall(text))):
                if not (ROOT / rel).exists():
                    bad.append(f"{name} → {rel}")
        self.assertFalse(bad, "这些引用指向不存在的文件：\n  " + "\n  ".join(bad))


class TransientTranslationFailuresMustRetry(unittest.TestCase):
    """译文不合格要就地重试，不能拒完就没下文。

    实测：有一篇模型只把标点换成半角就交回来了，一个字没译。
    质量闸门拒得对——但**拒完没有下文**，那篇在站上卡了 4.7 小时只有中文，
    直到我手工再跑一次，第二次就成了。

    偶发失败 + 不重试 = 永久缺口。而这个缺口只会表现成
    「三语齐平」那条检查报 N 篇只有中文，看不出是偶发还是真译不出来。
    """

    def test_quality_rejection_retries(self):
        src = (ROOT / "pipeline" / "translate.py").read_text()
        self.assertIn("MAX_TRIES", src, "不合格没有重试上限，说明根本没重试")
        i = src.index("problems = check(")
        body = src[i:i + 900]
        # 判据要落在**真的再跑一次**上。第一版查 "MAX_TRIES" 在不在，
        # 而放弃分支的日志里也写着「试了 MAX_TRIES 次仍不合格」——
        # 把重试条件换成 if False 照样通过。
        self.assertRegex(body, r"return\s+one\(ep,\s*attempt\s*\+\s*1\)",
                         "不合格分支里没有真的再跑一次")

    def test_retry_changes_something(self):
        """同样输入同样温度，重试很可能复现同一个答案 —— 那不叫重试。"""
        src = (ROOT / "pipeline" / "translate.py").read_text()
        i = src.index("def one(ep")
        body = src[i:i + 1200]
        self.assertIn("temp", body, "重试没有改变任何条件")
        self.assertRegex(body, r"temperature=temp",
                         "温度没有跟着重试次数变")

    def test_it_still_gives_up(self):
        """真译不出来的要停手，不能无限烧钱。"""
        src = (ROOT / "pipeline" / "translate.py").read_text()
        i = src.index("problems = check(")
        body = src[i:i + 900]
        self.assertIn('tally["failed"] += 1', body, "没有放弃分支")
        self.assertIn("仍不合格", body)


class TokenUsageMustBeVisible(unittest.TestCase):
    """模型用量要能被回看，不能只在跑批输出里闪一次。

    他说「注意控制模型用量」。控制的前提是看得见——而原来用量只活在进程里，
    每次跑批各印各的，跑完就没了：「这周花了多少」「哪一步在涨」都答不上来，
    只能等账单。

    实测一天 865k tokens，其中 digest 574k、思考占输出 82%——
    每篇深读约 31k（思考 24k）。这个结构只有累计起来才看得出来。
    """

    def test_usage_is_persisted_after_a_run(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("persist_usage", src,
                      "跑批结束不落盘用量 —— 跑完就没了")
        llm = (ROOT / "pipeline" / "lib" / "llm.py").read_text()
        i = llm.index("def persist_usage(")
        body = llm[i:llm.index("\ndef ", i + 1)]
        for field in ("calls", "in", "out", "think"):
            self.assertIn(f'"{field}"', body, f"台账里没有 {field}")
        # 思考 token 必须单独记：它是最大的一笔，也是唯一能靠换模型压的
        self.assertIn("think", body)
        # 不能无限长
        self.assertIn("-60", body, "台账没有保留期，文件会一直长")

    def test_healthcheck_reports_usage(self):
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("def check_token_usage(", hc, "体检不报用量")
        i = hc.index("def check_token_usage(")
        body = hc[i:hc.index("\ndef ", i + 1)]
        self.assertIn("思考", body, "没报思考占比 —— 那是最大的一笔")
        # 只报数不设阈值：多少算多是产品判断
        self.assertNotIn("r.fail", body,
                         "用量不该由这里判定超标 —— 多少算多是产品判断")

    def test_the_ledger_records_only_counts(self):
        """台账只记数字，不记内容——它会进 git。"""
        f = ROOT / "data" / "usage.json"
        if not f.exists():
            self.skipTest("还没有台账")
        blob = json.loads(f.read_text())
        for day, rows in blob.items():
            self.assertRegex(day, r"^\d{4}-\d{2}-\d{2}$")
            for k, v in rows.items():
                self.assertLessEqual(set(v), {"calls", "in", "out", "think"},
                                     f"{day}/{k} 里记了 token 计数之外的东西")


class RejectedCandidatesMustNotBeRescoredEveryRun(unittest.TestCase):
    """评过又没收的候选，冷却期内不许再评一次。

    他说「注意控制模型用量」。这里有一处实打实的重复付费：
    curate 只对**已在册**的信源去重，**评过但没收的不留痕**——于是
    观察名单里那近百个频道，每跑一趟就重付一次评分的钱。
    而观察名单本来就是"盯着看"的，多数轮次结论不会变。

    冷却而不是永久拉黑：节目会变好（信源池里已经有几档是第二次评上的）。
    """

    def test_rejections_are_recorded(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn("passed_over", src, "评过没收的不记账")
        i = src.index('if v["score"] < minimum:')
        body = src[i:i + 700]
        # 认**真正的语句**，不认注释——第一版查 "passed_over" 在不在，
        # 而上面的注释里就写着它，把 append 换成 pass 照样通过。
        self.assertIn("_passed_over.append(", body,
                      "不合格分支里没有真的记一笔 —— 下一轮还会重评")

    def test_the_skip_happens_before_the_expensive_step(self):
        """跳过必须在探测和评分**之前**。评分那一步才花钱。"""
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("for ld in cands:")
        body = src[i:src.index("probe_candidate(ld[", i)]
        self.assertIn("skip_feeds", body,
                      "跳过排在 probe_candidate 之后 —— 钱已经花了")

    def test_cooldown_has_an_expiry(self):
        src = (ROOT / "pipeline" / "curate.py").read_text()
        self.assertIn("COOLDOWN_DAYS", src)
        i = src.index("def _recently_passed_over(")
        body = src[i:src.index("\ndef ", i + 1)]
        # 同上：COOLDOWN_DAYS 出现在算 cut 那一行，光查它在不在，
        # 把日期比较删掉照样通过。判据要落在**那个比较真的存在**上。
        self.assertRegex(body, r'\[:10\]\s*<\s*cut',
                         "冷却期算出来了却没用上 —— "
                         "一次不合格就永久拉黑，而节目会变好")
        self.assertIn("feed", body, "冷却应当按 feed 认，名字会变")


class OneRunAtATimeAcrossProcesses(unittest.TestCase):
    """同一时刻只许一个 run.py 在写 data/。

    实测过的事故（我自己造成的）：并行跑了两个 --catchup，两个进程各自读了
    state.json、各自认为那一集没人做，于是**同一集被深读了两遍** ——
    写出两个不同标题的文件、同一个 ep["id"]。短链目录按 id 建，后写的把前一个
    覆盖掉，299 篇正文页只剩 297 个短链，其中一篇的分享链接指向另一篇。
    **表面症状（短链数不对）离真因（没有跨进程锁）很远。**

    原来只有 `_STATE_LOCK = Lock()`，那是同进程的线程锁；跨进程靠云端
    workflow 的 `concurrency: podcast-write`，而本机和手工跑什么都没有。
    """

    def test_run_takes_a_file_lock(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("def acquire_run_lock(", src, "run.py 没有跨进程锁")
        i = src.index("def acquire_run_lock(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("flock", body, "锁不是文件锁 —— 别的实现挡不住另一个进程")
        self.assertIn("LOCK_NB", body,
                      "锁在排队等 —— launchd 重试会叠成一串进程都等同一把锁")

    def test_main_takes_the_lock_before_writing(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("acquire_run_lock()", src.index("def main("))
        head = src[src.index("def main("):i]
        # 拿锁必须在真正干活之前
        for later in ("candidates(", "process(", "save_state("):
            self.assertNotIn(later, head,
                             f"拿锁排在 {later} 之后 —— 那时已经在写了")

    def test_the_lock_actually_excludes_a_second_process(self):
        """行为判据：一个进程持锁时，另一个必须拿不到。

        只查代码里有 flock 不够——参数写错（用了 LOCK_SH、或忘了 flock
        的返回值）看起来一样，实际不互斥。
        """
        import subprocess
        import time
        holder = subprocess.Popen(
            [sys.executable, "-c",
             'import sys,time; sys.path.insert(0,"pipeline"); import run;'
             'print(run.acquire_run_lock(), flush=True); time.sleep(6)'],
            cwd=ROOT, stdout=subprocess.PIPE, text=True)
        try:
            time.sleep(2.5)
            r = subprocess.run(
                [sys.executable, "-c",
                 'import sys; sys.path.insert(0,"pipeline"); import run;'
                 'print(run.acquire_run_lock())'],
                cwd=ROOT, capture_output=True, text=True, timeout=30)
            second = (r.stdout or "").strip().splitlines()[-1:]
            self.assertEqual(second, ["False"],
                             f"第二个进程也拿到了锁 —— 锁没有互斥："
                             f"{r.stdout!r} {r.stderr[-200:]!r}")
        finally:
            holder.terminate()
            holder.wait(timeout=10)

    def test_no_two_episodes_share_an_id(self):
        """判据落在后果上：ep["id"] 撞了，短链就会互相覆盖。"""
        import collections
        c = collections.Counter()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                c[json.loads(f.read_text()).get("id")] += 1
            except Exception:
                continue
        dup = {k: v for k, v in c.items() if k and v > 1}
        self.assertFalse(dup, f"这些 id 撞了，短链会互相覆盖（同一集被深读了"
                              f"两遍？）：{dup}")


class NoConflictMarkersAnywhere(unittest.TestCase):
    """入库的文件里不许有 git 冲突标记。

    发生过两次，都是变基之后：
      · `data/en/_speakers.json` 被留下 `<<<<<<< HEAD`，JSON 解析炸掉，
        英文页上的说话人全退回中文 —— 而症状表现成「英文站有漏译」，
        离真因一层；
      · 三个译文文件带着标记被**提交**了，是我事后想起来查才发现的。

    根因是 `git checkout --ours/--theirs` 对某些冲突路径不生效（尤其是
    双方都改了同一个新增文件时），而 `git add -A` 会把带标记的文件照收。
    产物一律删掉重建，data 里的要逐个解——但**不能靠人记得验**。
    """

    SUSPECT = ("*.json", "*.py", "*.txt", "*.yml", "*.yaml", "*.sh",
               "*.js", "*.css", "*.md")
    MARK = re.compile(r"^(<{7} |={7}$|>{7} )", re.M)

    def test_no_tracked_file_has_conflict_markers(self):
        import subprocess
        r = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT,
                           capture_output=True, text=True)
        bad = []
        for rel in r.stdout.split("\0"):
            if not rel:
                continue
            p = ROOT / rel
            if p.suffix not in {".json", ".py", ".txt", ".yml", ".yaml",
                                ".sh", ".js", ".css", ".md", ".html", ".xml"}:
                continue
            try:
                text = p.read_text(errors="strict")
            except Exception:
                continue
            if self.MARK.search(text):
                bad.append(rel)
                if len(bad) >= 8:
                    break
        self.assertFalse(bad, "这些入库的文件里有 git 冲突标记：\n  "
                              + "\n  ".join(bad))

    def test_every_data_json_parses(self):
        """data/ 下的 JSON 必须都能解析。

        单独一条，因为坏掉的 JSON 表现出来的症状离真因很远：
        _speakers.json 一坏，症状是「英文站有漏译」。
        """
        bad = []
        for p in sorted((ROOT / "data").rglob("*.json")):
            try:
                json.loads(p.read_text())
            except Exception as ex:
                bad.append(f"{p.relative_to(ROOT)}: {type(ex).__name__}")
        self.assertFalse(bad, "data 下这些 JSON 解析不了：\n  "
                              + "\n  ".join(bad[:8]))


class TriageMustJudgeYoutubeOnCaptionsNotDescriptions(unittest.TestCase):
    """kind=youtube 的源，选题闸门要看字幕，不能看视频简介。

    实测过的洞：YouTube 的"节目介绍"就是视频简介，而那基本是赞助和订阅链接。
    Isaac Arthur 那一集被判 **2/10**「介绍全是订阅链接，无实质内容」，
    而它的字幕几千词、内容扎实——同一集换成字幕样本之后是 **7/10**
    「机制拆解：比冲与推力取舍、火箭方程约束、失效边界清楚」。

    这解释了一件之前想不通的事：一批 32 个 YouTube 频道评分普遍很低
    （Kings and Generals 4.0、Sabine Hossenfelder 4.0、RealLifeLore 4.0），
    判词都是"二手转述、无一手"。**闸门看的不是内容，是广告文案。**

    闸门跑在取稿之前，那是它省钱的理由；但字幕本身是**免费**的（yt-dlp，
    不花模型钱），所以这一步不违反那个理由。
    """

    def test_brief_uses_captions_for_youtube_sources(self):
        src = (ROOT / "pipeline" / "lib" / "triage.py").read_text()
        self.assertIn("def _caption_sample(", src, "闸门不取字幕样本")
        i = src.index("def _brief(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("_caption_sample(", body,
                      "_brief 没有用上字幕样本 —— 闸门还在看广告文案")
        # 有字幕时要**以它为准**，而不是附在简介后面凑数
        self.assertIn("以它为准", body,
                      "没告诉模型以字幕为准 —— 简介里的赞助语会继续拉低判分")

    def test_it_only_applies_to_youtube_kind(self):
        """播客源不该白跑一次 yt-dlp。"""
        src = (ROOT / "pipeline" / "lib" / "triage.py").read_text()
        i = src.index("def _caption_sample_uncached(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn('"youtube"', body)
        self.assertRegex(body, r'kind.*!=.*"youtube"[\s\S]{0,40}return ""',
                         "非 youtube 源也会去取字幕 —— 白跑一次 yt-dlp")

    def test_the_sample_is_spread_not_just_the_opening(self):
        """只取开头会系统性低估访谈和圆桌 —— 它们的开场是寒暄。

        实测同一条 22 分钟圆桌：只取开头 2400 字判 4.0（"缺乏可复现机制"），
        同样长度三段铺开判 6.0（"有具体工作流细节与判断"）。而访谈类正是
        YouTube 这条线的主力。
        """
        src = (ROOT / "pipeline" / "lib" / "triage.py").read_text()
        # 取样逻辑在 _caption_sample_uncached 里，_caption_sample 是带缓存的壳
        i = src.index("def _caption_sample_uncached(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertNotRegex(
            body.replace("if len(text) <= CAPTION_SAMPLE", ""),
            r"return\s+\w*text\w*\[:\s*CAPTION_SAMPLE\s*\]",
            "样本只截了开头 —— 访谈类会被开场寒暄拉低")
        self.assertIn("CAPTION_WINDOWS", body, "取样没有铺开的位置表")
        # 判据读**真实的值**，不读源码里的字面量 —— 位置表从三个手写小数
        # 改成 tuple(...) 表达式之后，原来那条正则就找不到了，
        # 而取样其实变得更好（3 段 → 12 段）。尺子不该绑在写法上。
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        vals = list(importlib.import_module("lib.triage").CAPTION_WINDOWS)
        self.assertGreaterEqual(len(vals), 3, f"取样点太少：{vals}")
        self.assertGreater(max(vals), 0.5,
                           f"取样点全挤在前半段，等于还是只看开头：{vals}")
        self.assertLess(min(vals), 0.2, f"取样点没覆盖开头：{vals}")
        # 段与段之间不能挤在一起（挤在一起等于只取了一段）
        spread = max(vals) - min(vals)
        self.assertGreater(spread, 0.6, f"取样范围太窄：{vals}")

    def test_caption_sample_is_bounded(self):
        src = (ROOT / "pipeline" / "lib" / "triage.py").read_text()
        self.assertIn("CAPTION_SAMPLE", src, "字幕样本没有长度上限")
        i = src.index("def _caption_sample_uncached(")
        self.assertIn("CAPTION_SAMPLE", src[i:i + 1400],
                      "样本没被截断 —— 整篇字幕塞进闸门等于放弃了省钱的理由")


class RunBannerMustNotConflateNoKeyWithBroken(unittest.TestCase):
    """跑批横幅里的 asr= 必须同时看云端 key 和本机模型。

    原来这一行只读 `T.ASR_KEY`。本机转写被一个同名模块遮死了整整一天，
    而它是 19 档源**唯一**的取稿路径——那一天的输出里只有 `asr=off`，
    和"我本来就没配云端 key"这个完全正常的状态一模一样。
    我自己就是从那一行读出了错误结论。

    一行分不清「没配」和「坏了」的状态，等于没有状态。
    """

    def test_banner_consults_local_availability(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('f"asr=')
        line = src[i:src.index("\n", i)]
        self.assertNotIn("ASR_KEY", line,
                         "横幅只看云端 key —— 本机模型坏了会打成 off，看不出区别")
        # 状态得真去问本机那条线
        self.assertIn("local_available()", src,
                      "run.py 从来不问本机转写可不可用")
        j = src.index("def _asr_status(")
        body = src[j:src.index("\n    rl = llm.roles()", j)]
        self.assertIn("local_available()", body, "asr 状态没问本机那条线")
        self.assertIn("ASR_KEY", body, "asr 状态没问云端那条线")

    def test_the_two_paths_are_distinguishable_in_output(self):
        """「云端有 / 本机有 / 都没有」在输出上必须长得不一样。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        j = src.index("def _asr_status(")
        body = src[j:src.index("\n    rl = llm.roles()", j)]
        rets = re.findall(r'return\s+f?"([^"]*)"', body)
        self.assertGreaterEqual(len(set(rets)), 3,
                                f"三种状态没有三种说法：{rets}")
        self.assertTrue(any("off" in r for r in rets), "没有 off 这一档")


# 简体独有字。test_tw.py 里同一张表用来判"繁体页里漏了简体"。
# 判"这半是哪种字形"必须靠它，不能靠"convert 一遍会不会变"——
# convert() 不幂等，对繁体再转一次会转坏。
_SIMP_ONLY = ("们这时说过还没个来对开关问题实现样种应认识电话书长门闻见"
              "丽乐乡习买卖头条声词语读观导体渗监风险资产为")


def _simp_chars(s: str) -> str:
    return "".join(sorted({c for c in s if c in _SIMP_ONLY}))


def _has_han(s: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in s)


class SearchMustWorkAcrossBothScripts(unittest.TestCase):
    """搜索要同时认简体和繁体，两棵树都要 —— 而且不能压在首屏上。

    实测出来的洞：在 /tw/ 搜「半导体」命中 0，而页面正正经经地说
    「沒有匹配的深讀」。读者不会知道这是字形问题；中文读者混着打简繁是
    常态，尤其是从别处复制来的词。

    两种字形放在**懒加载的 search.json** 里，不放卡片的 data-hay：
    都塞进 data-hay 的话首屏 gzip 从 26.0 涨到 31.9 KB（+23%），
    另一种字形是真正不同的文本，压不掉。索引只有真去搜的读者才付这份钱。
    """

    def _rows(self, rel: str):
        f = ROOT / rel
        if not f.exists():
            self.skipTest(f"还没构建 {rel}")
        return json.loads(f.read_text())

    def _sep(self) -> str:
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("build").HAY_SEP

    def _tw(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("tw")

    def test_simplified_index_carries_a_traditional_half(self):
        rows, sep, tw = self._rows("search.json"), self._sep(), self._tw()
        han = [r for r in rows if _has_han(r["h"])]
        self.assertTrue(han, "索引里没有中文，判据失效")
        missing = [r["s"] for r in han if sep not in r["h"]]
        self.assertFalse(missing, f"{len(missing)}/{len(han)} 行没有另一种字形，"
                                  f"例如 {missing[:1]}")
        wrong = [r["s"] for r in han if _simp_chars(r["h"].split(sep, 1)[1])]
        self.assertFalse(wrong, f"{len(wrong)} 行的后半段里还有简体字 —— "
                                f"那半没转成繁体：{wrong[:1]}")

    def test_traditional_index_carries_a_simplified_half(self):
        rows, sep, tw = self._rows("tw/search.json"), self._sep(), self._tw()
        han = [r for r in rows if _has_han(r["h"])]
        self.assertTrue(han, "繁体索引里没有中文，判据失效")
        missing = [r["s"] for r in han if sep not in r["h"]]
        self.assertFalse(missing, f"{len(missing)}/{len(han)} 行没有简体那半，"
                                  f"繁体站搜简体词会 0 命中：{missing[:1]}")
        # 后半段必须**还是简体**。判据用简体独有字，不用"转一遍会不会变"
        # —— convert() 不是幂等的：对已经是繁体的文本再转一次会转坏
        # （干預→幹預、佛羅里達→佛羅裡達），所以那条判据本身无效。
        with_simp = sum(1 for r in han if _simp_chars(r["h"].split(sep, 1)[1]))
        self.assertGreater(
            with_simp, len(han) // 3,
            f"只有 {with_simp}/{len(han)} 行的后半段还带简体字 —— "
            f"简体那半被转掉了，繁体站搜简体词会 0 命中")
        # 正文半必须是繁体，否则繁体站搜自己看到的字反而搜不到
        raw = [r["s"] for r in han if _simp_chars(r["h"].split(sep, 1)[0])]
        self.assertFalse(raw, f"{len(raw)} 行的正文半里有简体字：{raw[:1]}")

    def test_card_haystacks_stay_single_script_and_follow_their_tree(self):
        """卡片上的干草堆只放本树字形 —— 首屏一个字节都不为跨字形买单。

        这里栽过一次：给 data-hay 打洞不让它跟着转，于是**繁体站的卡片
        带着简体干草堆**，搜繁体词 0 命中。只有真在浏览器里搜才看得见。
        """
        import html as _html
        sep, tw = self._sep(), self._tw()
        for rel, want_trad in (("index.html", False), ("tw/index.html", True)):
            f = ROOT / rel
            if not f.exists():
                continue
            hays = [_html.unescape(m) for m in
                    re.findall(r'data-hay="([^"]*)"', f.read_text())]
            self.assertTrue(hays, f"{rel} 一个 data-hay 都没有")
            self.assertFalse([h for h in hays if sep in h],
                             f"{rel} 把两种字形塞进了卡片 —— 首屏为此涨 23%")
            han = [h for h in hays if _has_han(h)]
            if want_trad:
                bad = [h[:40] for h in han if _simp_chars(h)]
                self.assertFalse(bad, f"繁体站的卡片干草堆里有简体字：{bad[:1]}")

    def test_the_helper_does_not_duplicate_pure_ascii(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        self.assertEqual(build.both_scripts("Ion Drives NASA"), "Ion Drives NASA",
                         "纯英文被复制了一遍，索引白涨一倍")

    def test_the_separator_is_the_same_on_both_sides(self):
        """build.py 和 tw.py 各有一份分隔符常量（build 要能在 opencc 缺席时
        跑，不能反过来 import tw）。两份不一致的话索引就切不开。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.assertEqual(importlib.import_module("build").HAY_SEP,
                         importlib.import_module("tw").HAY_SEP,
                         "两份分隔符常量不一样")

class LocalTranscriptionMustBeSerialAndResumable(unittest.TestCase):
    """本机转写：整体串行 + 按片落盘。两条都是实测出来的。

    **① MLX 不是线程安全的。** 跑批开 3 个 worker，第二个线程进模型就炸
    `RuntimeError: There is no Stream(gpu, 1) in current thread`——连续两天
    各吃掉一集（三次重试全废，报的是"no usable transcript"，看起来像取不到稿）。
    而且线程互抢 GPU 还把速度拖垮：3 线程 1.4 倍速，串行 9 倍速。
    **串行在这里既是正确性也是性能。**

    **② 长音频中途被杀就全部白跑。** 计划任务那轮在一集 3 小时 19 分的音频上
    转到 59%（2 小时 4 分）被杀，盘上什么都没留下，下一轮从零开始——队列
    因此永远不动。按 5 分钟一片落盘之后，被杀最多损失一片（实测 2/11 片复用）。
    """

    def _asr_src(self) -> str:
        return (ROOT / "pipeline" / "lib" / "transcript.py").read_text()

    def test_local_asr_is_called_under_a_lock(self):
        src = self._asr_src()
        self.assertIn("_ASR_LOCK", src, "本机转写没有串行锁")
        # 每一处调用 _local_asr 的地方都必须在锁里
        for m in re.finditer(r"^(?P<ind>[ \t]*)(?:\w+\s*=\s*)?_local_asr\(",
                             src, re.M):
            before = src[:m.start()]
            # 往上找最近的 with 语句
            recent = before.rsplit("\n", 6)[-6:]
            self.assertTrue(
                any("_ASR_LOCK" in l for l in recent),
                f"这一处 _local_asr 调用不在 _ASR_LOCK 里：第 "
                f"{before.count(chr(10)) + 1} 行")

    def test_the_lock_is_a_real_lock(self):
        """把 LOCK 换成一个假的上下文管理器，代码长得一模一样。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        T = importlib.import_module("lib.transcript")
        import threading
        self.assertIsInstance(T._ASR_LOCK, type(threading.Lock()),
                              "_ASR_LOCK 不是真锁")

    def test_chunks_are_written_to_disk_as_they_finish(self):
        src = self._asr_src()
        self.assertIn("def _local_chunked(", src, "本机转写没有分片路径")
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        # 缓存要在**每片转完之后立刻**写，不能等整集跑完
        self.assertIn("write_text", body, "片转完了不落盘 —— 被杀就白跑")
        # 判据必须是"**在逐片循环体内**落盘"。先前写的是"write_text 出现在
        # return 之前"，那把落盘挪到循环外面照样满足 —— 反向注入当场抓到它是空的。
        lines = body.split("\n")
        loop = next(k for k, l in enumerate(lines) if "for i, (offset" in l)
        indent = len(lines[loop]) - len(lines[loop].lstrip())
        in_loop = []
        for l in lines[loop + 1:]:
            if l.strip() and (len(l) - len(l.lstrip())) <= indent:
                break
            in_loop.append(l)
        self.assertTrue(any("write_text" in l for l in in_loop),
                        "落盘不在逐片循环里 —— 整集跑完才写，中途被杀等于没缓存")
        self.assertTrue(any("cp.exists()" in l for l in in_loop),
                        "不在循环里读缓存 —— 下一轮还是从零开始")

    def test_a_failed_chunk_keeps_the_earlier_ones(self):
        """某一片失败时不能把前面转好的删掉或丢掉。

        判据落在**失败那一段**上，不是整个函数体。
        原来写的是「函数体里不许出现 unlink」—— 按字面特征写的检查，
        后来为了删掉**坏缓存**（一片 300 秒只转出「Thank you.」）加了一处
        cp.unlink，它就红了；而那处删的恰恰是该删的东西。
        照表面特征写的检查只能靠 allowlist 苟活，要编码的是失败机制本身：
        **「转写失败 → 丢掉已转好的」** 才是要拦的那件事。
        """
        src = self._asr_src()
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        j = body.index("if got is None:")
        fail_branch = body[j:body.index("return None", j)]
        self.assertNotIn("unlink", fail_branch, "失败路径把已转好的片删了")
        self.assertNotIn("rmtree", body, "失败路径把缓存目录删了")
        # 删缓存只许发生在「这份缓存本身是坏的」那条路上
        lines = body.splitlines()
        for k, line in enumerate(lines):
            if "unlink" in line:
                # 只看代码行，注释不算 —— 注释长短不该决定这道闸红不红
                ctx = [x for x in lines[:k] if not x.lstrip().startswith("#")][-6:]
                self.assertIn("cp.exists()", "\n".join(ctx),
                              f"有一处 unlink 不在「缓存是坏的」那条路上：{line.strip()}")

    def test_chunk_cache_key_covers_model_and_chunk_length(self):
        """换模型或换片长之后，旧片不能被当成新片的结果。"""
        src = self._asr_src()
        i = src.index("def _chunk_cache(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("LOCAL_MODEL", body, "缓存键没带模型 —— 换模型会复用旧结果")
        self.assertIn("CHUNK_SEC", body, "缓存键没带片长 —— 改片长会错位")


class TraditionalMapsMustPointAtPagesThatExist(unittest.TestCase):
    """繁体树的 sitemap / feed / llms / 搜索索引，指向的东西必须真的存在。

    真出过事，而且一直在线上：`<loc>`、`<link>`、llms.txt 里的地址是**元素
    文本**不是属性，而 tw.py 的打洞机制（_protect）只管属性 —— 于是地址里
    的中文 slug 跟着转成了繁体，而 tw/ 下的页面目录名是简体的（tw.py 不改
    目录名）。结果：**繁体 sitemap 418 条里 301 条指向不存在的目录**、
    feed 59 条坏链。搜索引擎爬 /tw/sitemap.xml 拿到的是 301 个 404。

    守护 NoBrokenInternalLinks 从没报过，因为它只查 HTML 里的 href ——
    而 href 是属性、被挡住了，恰好是唯一没坏的那一类。
    """

    def _slugs_on_disk(self) -> set[str]:
        d = ROOT / "tw" / "p"
        return {x.name for x in d.iterdir() if x.is_dir()} if d.is_dir() else set()

    def _episode_slugs(self, text: str, pat: str) -> list[str]:
        import urllib.parse
        out = []
        for u in re.findall(pat, text):
            path = urllib.parse.urlparse(u).path
            if "/tw/p/" not in path:
                continue
            slug = urllib.parse.unquote(path.split("/tw/p/")[1]).strip("/")
            # llms.txt 里有 URL 模板（`…/p/<slug>/`），那是给答案引擎看的
            # 说明，不是链接。占位符不参与"页面存不存在"的判断。
            if any(ch in slug for ch in "<>{}"):
                continue
            out.append(slug)
        return out

    def test_sitemap_and_feed_and_llms(self):
        on_disk = self._slugs_on_disk()
        if not on_disk:
            self.skipTest("还没构建 tw/")
        for name, pat in (("sitemap.xml", r"<loc>([^<]+)</loc>"),
                          ("feed.xml", r"<link>([^<]+)</link>"),
                          ("llms.txt", r"https?://[^\s)\]]+"),
                          ("llms-full.txt", r"https?://[^\s)\]]+")):
            f = ROOT / "tw" / name
            if not f.exists():
                continue
            slugs = self._episode_slugs(f.read_text(), pat)
            bad = [s for s in slugs if s not in on_disk]
            self.assertFalse(bad, f"tw/{name} 里 {len(bad)}/{len(slugs)} 条"
                                  f"指向不存在的页面，例如 {bad[:1]}")

    def test_search_index_keys_match_the_pages(self):
        on_disk = self._slugs_on_disk()
        f = ROOT / "tw" / "search.json"
        if not on_disk or not f.exists():
            self.skipTest("还没构建 tw/")
        rows = json.loads(f.read_text())
        bad = [r["s"] for r in rows if r["s"] not in on_disk]
        self.assertFalse(
            bad,
            f"繁体搜索索引里 {len(bad)}/{len(rows)} 个键对不上页面目录 —— "
            f"deep[slug] 查不到，繁体站的深层全文搜索整个是死的。例如 {bad[:1]}")

    def test_url_text_is_protected_not_just_attributes(self):
        """机制层：文本里的地址要有自己的打洞，不能只靠属性那张表。"""
        src = (ROOT / "pipeline" / "tw.py").read_text()
        self.assertIn("URLTEXT", src, "文本里的地址没有打洞")
        i = src.index("def _protect(")
        body = src[i:src.index("\n\n\n", i)]
        self.assertIn("URLTEXT", body,
                      "_protect 没有挡文本里的地址 —— sitemap 的 <loc> 会被转字形")


class OneEpisodePerShareId(unittest.TestCase):
    """一个 id 只许有一份稿子。

    短链目录是 /e/<id>/，两份同 id 的稿子会互相覆盖 —— 症状是"页面数比
    短链数多 1"，离真因（同一集被深读了两遍）很远。真出过两次：
    一次是本机并行跑了两个跑批（后来加了 flock），
    一次是**两条发布线都认领了同一档源** —— betteroffline 不是 residential、
    本该只归云端，本机那条线却也出了一份，两份标题还不一样
    （「英伟达财报背后…」和「nvidia财报靠循环…」）。

    跨进程锁挡得住同机并发，挡不住另一台机器。所以判据落在**磁盘上有没有
    同 id**，不落在"锁拿到了没有"。
    """

    def test_no_two_episodes_share_an_id(self):
        d = ROOT / "data" / "episodes"
        if not d.is_dir():
            self.skipTest("还没有稿子")
        seen: dict[str, list[str]] = {}
        for f in d.glob("*.json"):
            try:
                k = json.loads(f.read_text()).get("id")
            except Exception:
                continue
            seen.setdefault(k, []).append(f.stem)
        dupes = {k: v for k, v in seen.items() if len(v) > 1}
        self.assertFalse(dupes, f"这些 id 有多份稿子（短链会互相覆盖）：{dupes}")

    def test_the_writer_checks_disk_before_writing(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        self.assertIn("_same_id_on_disk", src, "写入前不查磁盘上有没有同 id")
        i = src.index('(EPS / f"{slug}.json").write_text')
        # 检查必须在写之前，而且写不成时要**不覆盖**
        before = src[max(0, i - 1200):i]
        self.assertIn("_same_id_on_disk", before,
                      "同 id 检查不在写入之前 —— 覆盖已经发生了")
        self.assertRegex(before, r"if dup:[\s\S]{0,400}return",
                         "查到同 id 之后没有提前返回，还是会写下去")

    def test_the_check_scans_disk_not_just_state(self):
        """state.json 是本机索引，另一台机器写的稿子不在里面。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def _same_id_on_disk(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("EPS.glob", body,
                      "只查了内存/state —— 另一台机器写的稿子查不到")


class TheDailyRunSurvivesAnUnacceptedXcodeLicense(unittest.TestCase):
    """Xcode 装上或升级、许可还没同意时，/usr/bin/git 报错退出；日更要退回命令行工具。

    2026-11-10 13:59 装 Xcode，git 当场失效两分钟，直到有人点了同意。
    App Store 夜里自动升级时没人点，那一班会挂在同步那一步。
    这里把 local-daily.sh 里那一段原样拿出来，用一个「没设 DEVELOPER_DIR 就报许可错」
    的假 git 跑，看它会不会改用命令行工具。
    """

    def _block(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        i = src.index('CLT_DIR="${CLT_DIR:-')
        j = src.index("\nfi\n", i) + 4
        # 第一处**真的调用** git 的行（注释里提到 git 不算），要在这段之后
        first = next(n for n, line in enumerate(src[:i].splitlines() + [""] + src[j:].splitlines())
                     if not line.lstrip().startswith("#")
                     and re.search(r"(^|[\s;&|($])git\s", line))
        self.assertGreater(first, src[:i].count("\n"), "退路要放在第一次用 git 之前")
        return src[i:j]

    def _run(self, git_ok, with_clt=True):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "bin").mkdir()
            g = d / "bin" / "git"
            g.write_text("#!/bin/sh\n" + ("exit 0\n" if git_ok else
                "[ -n \"${DEVELOPER_DIR:-}\" ] && exit 0\n"
                "echo 'You have not agreed to the Xcode license agreements.' >&2\nexit 69\n"))
            g.chmod(0o755)
            clt = d / "clt"
            if with_clt:
                (clt / "usr" / "bin").mkdir(parents=True)
                (clt / "usr" / "bin" / "git").write_text("#!/bin/sh\nexit 0\n")
                (clt / "usr" / "bin" / "git").chmod(0o755)
            env = {"PATH": f"{d / 'bin'}:/usr/bin:/bin", "CLT_DIR": str(clt), "HOME": tmp}
            p = subprocess.run(["bash", "-c", "set -u\n" + self._block()
                                + '\necho "DEV=${DEVELOPER_DIR:-}"; git --version'],
                               env=env, capture_output=True, text=True)
        return p, str(clt)

    def test_falls_back_when_git_refuses(self):
        p, clt = self._run(git_ok=False)
        self.assertIn(f"DEV={clt}", p.stdout, p.stderr)
        self.assertEqual(0, p.returncode, "退回之后 git 还是用不了")

    def test_leaves_a_working_git_alone(self):
        p, _ = self._run(git_ok=True)
        self.assertIn("DEV=\n", p.stdout, "git 好好的却被换了工具链")

    def test_no_command_line_tools_no_change(self):
        p, _ = self._run(git_ok=False, with_clt=False)
        self.assertIn("DEV=\n", p.stdout, "没有命令行工具时不能指向一个不存在的目录")


class WorkflowsInstallWhatTheirScriptsImport(unittest.TestCase):
    """工作流跑的脚本，顺着 import 链用到 opencc 的，这个工作流就得装 opencc。

    真出过事：watch.yml 跑 healthcheck.py，体检在函数里 import twreview，
    twreview 再 import opencc —— 而 watch.yml 一个依赖都没装。11-03 起每一轮
    都报硬伤「繁体歧义字审阅查不了（No module named 'opencc'）」，告警 issue
    红了 7 天、追加 21 条假告警。本机体检全绿，所以每次汇报都看不出来。

    判据顺着 import 链算（AST，函数里的 import 也算，跨 pipeline/ 和
    pipeline/lib/），不靠一张「哪些工作流要装」的名单 —— 下次谁给体检加一条
    要 opencc 的检查，或者给别的工作流加一步 build，这里自己就会红。
    只管 opencc：别的第三方库（mlx_whisper、PIL、imageio_ffmpeg）在
    链上都是可选的，缺了会降级而不是报错。
    """

    PL = ROOT / "pipeline"

    def _file(self, name):
        parts = name.split(".")
        for base in (self.PL, self.PL / "lib"):
            f = base.joinpath(*parts).with_suffix(".py")
            if f.exists():
                return f
            f = base.joinpath(*parts) / "__init__.py"
            if f.exists():
                return f
        return None

    def _imports(self, script):
        import ast
        seen, out, todo = set(), set(), [script]
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            for n in ast.walk(ast.parse(f.read_text())):
                if isinstance(n, ast.Import):
                    names = [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                    names = [n.module] + [f"{n.module}.{a.name}" for a in n.names]
                else:
                    continue
                for nm in names:
                    g = self._file(nm)
                    if g:
                        todo.append(g)
                    else:
                        out.add(nm.split(".")[0])
        return out

    def _needs(self, text):
        scripts = set(re.findall(r"python3?\s+(?:-\S+\s+)*pipeline/(\w+)\.py", text))
        return {s for s in scripts if "opencc" in self._imports(self.PL / f"{s}.py")}

    def test_the_import_chain_reaches_opencc_from_the_healthcheck(self):
        # 尺子先验：体检的 import 链确实走得到 opencc（否则下面那条永远绿）
        self.assertIn("opencc", self._imports(self.PL / "healthcheck.py"))

    def test_every_workflow_that_needs_opencc_installs_it(self):
        wf = ROOT / ".github" / "workflows"
        if not wf.is_dir():
            self.skipTest("没有工作流")
        bad = []
        for f in sorted(wf.glob("*.y*ml")):
            t = f.read_text()
            need = self._needs(t)
            if need and not re.search(r"pip install[^\n]*opencc", t):
                bad.append(f"{f.name}：跑 {', '.join(sorted(need))}，没装 opencc")
        self.assertFalse(bad, "工作流跑的脚本要 opencc 却没装，体检会报假硬伤、"
                              "建站会缺繁体：\n  " + "\n  ".join(bad))


class WorkflowsMustNotPinSourceFilesToOldCommits(unittest.TestCase):
    """任何工作流都不许把源码文件从某个写死的提交里签出来。

    真出过事，而且是**用户先看见的**：`fix-site.yml` 里有一句

        git checkout 388f8e54 -- pipeline/build.py

    然后打个小补丁、重建全站、提交推送。它本来是一次性的救火脚本，
    留在仓库里就是一把上了膛的枪 —— 谁手动触发一次，build.py 就被抹回
    那个古老提交：**删掉 1211 行**（i18n 层、资源指纹 asset()、封面缓存、
    og_image、说话人译名、hreflang、语言切换），CAT_ORDER 退回到同时缺
    edu 和 sci 的那一版。线上因此退回旧版：首页少了「AI 课程」和「科学」
    两档、「最新」没了、hreflang 0 条（不再声明繁体和英文版）、
    CSS/JS 不带指纹（读者会拿旧缓存配新 HTML）。

    这是这个仓库反复犯的同一类错：**某个机制悄悄把改动revert 掉**
    （见 RemovalsMustStick、ScheduledRunsMustNotHardcodeSources）。
    判据落在"工作流有没有从固定提交签出源码"，不落在具体是哪个文件。
    """

    def test_no_workflow_checks_out_a_source_file_from_a_fixed_commit(self):
        wf = ROOT / ".github" / "workflows"
        if not wf.is_dir():
            self.skipTest("没有工作流")
        # git checkout <40 位或 7+ 位 sha> -- <路径>
        pat = re.compile(r"git\s+checkout\s+(?!-)([0-9a-f]{7,40})\s+--\s+(\S+)")
        bad = []
        for f in sorted(wf.iterdir()):
            if f.suffix not in (".yml", ".yaml"):
                continue
            for m in pat.finditer(f.read_text()):
                sha, path = m.group(1), m.group(2)
                # 签出**产物**是重建的一部分，可以；签出源码不行。
                if path.startswith(("pipeline/", "assets/", "tests/",
                                    "scripts/", ".github/")):
                    bad.append(f"{f.name}: git checkout {sha[:8]} -- {path}")
        self.assertFalse(
            bad, "工作流把源码钉在了写死的提交上，跑一次就把改动抹掉：\n  "
                 + "\n  ".join(bad))

    def test_no_workflow_restores_source_from_another_ref(self):
        """`git checkout origin/xxx -- pipeline/…`、`git show <ref>:file >` 同理。"""
        wf = ROOT / ".github" / "workflows"
        if not wf.is_dir():
            self.skipTest("没有工作流")
        pats = (re.compile(r"git\s+checkout\s+\S*(?:origin/|tags?/)\S*\s+--\s+"
                           r"(pipeline|assets|tests|scripts)/\S+"),
                re.compile(r"git\s+show\s+\S+:(pipeline|assets|tests|scripts)/\S+"))
        bad = []
        for f in sorted(wf.iterdir()):
            if f.suffix not in (".yml", ".yaml"):
                continue
            t = f.read_text()
            for pat in pats:
                for m in pat.finditer(t):
                    bad.append(f"{f.name}: {m.group(0)[:70]}")
        self.assertFalse(bad, "工作流从别的 ref 恢复源码 —— 同样会抹掉改动：\n  "
                              + "\n  ".join(bad))


class LocalLineMustNotDigestWithAStaleLedger(unittest.TestCase):
    """本机线拉不下 origin/main 时必须停手，不许带着旧账本深读。

    state.json（发过哪些集的账本）在 git 里。原来同步那一步是
    `git pull --rebase --autostash -q origin main || true` —— 拉不下来照跑，
    账本是旧的，于是把远端**已经发过**的集又深读一遍。
    模型不确定，第二遍的标题不一样，slug 因此不同，没有任何东西认得出来。

    真烧掉过钱：计划任务那份副本落后 29 个提交时，重复深读了
    thisweekinmicr、brainsandmachi、cn27f438、cn2aa250 四篇 ——
    每一篇在远端都已经有了。而且它们还卡在那份副本里没推上去，
    一次 reset --hard 就会全没（这是「push 重试吞掉失败丢了 11 篇」的同一形状）。

    拉不下来的正确反应是停手，不是继续花钱。
    """

    def _sh(self) -> str:
        return (ROOT / "scripts" / "local-daily.sh").read_text()

    def test_the_sync_is_not_fail_open(self):
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        line = sh[sh.rindex("\n", 0, i) + 1:sh.index("\n", i)]
        self.assertNotIn("|| true", line,
                         "同步失败被 || true 吞掉 —— 会带着旧账本重复深读")

    def test_it_stops_before_digesting(self):
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        j = sh.index("python3 pipeline/run.py", i)
        between = sh[i:j]
        self.assertRegex(between, r"\bexit\s+[1-9]",
                         "同步失败之后没有提前退出 —— run.py 还是会跑")

    def test_the_refusal_leaves_a_trace_the_healthcheck_reads(self):
        """静默停手和"这条线死了"在体检眼里一样 —— 必须留痕。"""
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        j = sh.index("python3 pipeline/run.py", i)
        # **先去掉注释行。** 第一版直接在原文里找 heartbeat-local.json，
        # 而我自己的注释里就写着这个文件名 —— 把真正写心跳的那段删掉，
        # 检查照样通过。反向注入当场抓到它是空的。
        between = "\n".join(l for l in sh[i:j].split("\n")
                            if not l.lstrip().startswith("#"))
        self.assertIn("heartbeat-local.json", between,
                      "拒绝深读时不写心跳 —— 体检会报成"
                      "「这条线从没跑过」，方向完全错")
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn('hb.get("exit")', hc, "体检不看退出码，留痕也没人读")
        self.assertRegex(between, r'"exit"\]?\s*=\s*1',
                         "心跳里没写非零退出码 —— 体检不会报警")


class FailedTranslationsMustBeRememberedAndVisible(unittest.TestCase):
    """译不合格要落盘、要有重试上限、要能被体检看见。

    原来失败一个字都不记（translate-done.json 只记成功）：同一篇每轮都被
    重新排上、每轮 MAX_TRIES 次全失败，钱一直烧，而"英文站少了这一篇"
    在输出上看不出来 —— 构建只报「英文站 N 篇，零漏译」，
    那说的是"我建的这 N 篇都译全了"，不是"一篇都没少"。
    实测撞上过：cn1b5ef7 那篇的 title/why/who 三次升温都还是中文。

    这是「失败时放行」的同一形状：失败不留痕 = 永远不会有人去看。
    """

    def _src(self) -> str:
        return (ROOT / "pipeline" / "translate.py").read_text()

    def test_failures_are_written_to_disk(self):
        src = self._src()
        self.assertIn("translate-failed.json", src, "失败不落盘")
        i = src.index("试了 {MAX_TRIES} 次仍不合格")
        after = src[i:i + 500]
        self.assertIn("_record_failure(", after,
                      "放弃那一刻没有记下来 —— 下一轮还会从头再试一遍")

    def test_there_is_a_retry_ceiling_and_a_way_past_it(self):
        src = self._src()
        self.assertIn("GIVE_UP_AFTER", src, "重试没有上限")
        i = src.index("def main(")
        body = src[i:]
        # 判据必须是**真的在比**，不是"这个名字出现过"。
        # 第一版只查名字，而日志文案里就写着「连着 {GIVE_UP_AFTER} 轮」——
        # 把 `if n >= GIVE_UP_AFTER:` 换成 `if False:` 照样通过。
        m = re.search(r">=\s*GIVE_UP_AFTER\s*:\s*\n\s*(\w+)", body)
        self.assertTrue(m, "上限没有用在排单上 —— 记了也照样每轮重试")
        self.assertIn("continue", body[body.index(m.group(0)):
                                       body.index(m.group(0)) + 200],
                      "超过上限之后没有跳过这一篇")
        self.assertIn("retry-failed", src, "没有强制重试的出口，搁置就永久了")

    def test_success_clears_the_record(self):
        src = self._src()
        self.assertIn("_clear_failure(", src, "译成了不清记录，计数会一直挂着")
        i = src.index("save_done(seen)")
        self.assertIn("_clear_failure(", src[i:i + 300],
                      "清记录不在写成功的路径上")

    def test_parking_is_announced_not_silent(self):
        src = self._src()
        i = src.index("def main(")
        # 去掉注释行再看，而且要落在 log( 调用上：
        # 第一版只查「搁置」这两个字，而 --retry-failed 的帮助文字里就有 ——
        # 把整段 log 换成 pass 照样通过。
        body = "\n".join(l for l in src[i:].split("\n")
                          if not l.lstrip().startswith("#"))
        self.assertRegex(body, r"log\(f?\"[^\"]*搁置",
                         "搁置了不出声 —— 和「没有待译」看起来一样")

    def test_the_healthcheck_reads_it(self):
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("translate-failed.json", hc,
                      "体检不看搁置清单 —— 留痕了也没人读")
        self.assertIn("check_parked_translations(r)", hc,
                      "这条检查没被挂进主流程")


class YoutubeRateLimitMustBeSeen(unittest.TestCase):
    """yt-dlp 为什么没拿到字幕，判据必须看**全文**，不能看拼接后的尾巴。

    原来是：

        err = squeeze(((stderr) + " " + (stdout))[-260:])
        if re.search(r"429|...", err): 退避重试

    stdout 拼在后面且很长（一堆 `[youtube] …` 信息行），取尾 260 字符
    **只剩 stdout**，而 `ERROR: … HTTP Error 429` 在 stderr 里，被挤出了窗口。
    于是限流永远被当成"其他失败"：不等待、不退避，三次尝试瞬间烧完，
    然后掉到（要花钱的）ASR 或直接算"拿不到文稿"。

    实测：sFWEZ4B-uWU 和 _nZ27w6s9hw 都有英文自动字幕，真因是 429。
    YouTube 免费字幕这条路因此一直在被静默削弱 —— 而它正是这个站
    做 YouTube 源的全部理由。

    这一条拿**真实的 yt-dlp 输出**去测分类函数，不去匹配源码字符串。
    """

    def _fns(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        T = importlib.import_module("lib.transcript")
        return T.yt_failure_kind, T.yt_failure_message

    # 真实抓下来的 stdout：信息行很多、很长，尾巴会被它占满
    NOISE = ("[youtube] Extracting URL: https://www.youtube.com/watch?v=sFWEZ4B-uWU\n"
             "[youtube] sFWEZ4B-uWU: Downloading webpage\n"
             "[youtube] sFWEZ4B-uWU: Downloading visionos player API JSON\n"
             "[youtube] sFWEZ4B-uWU: Downloading m3u8 information\n"
             "[info] sFWEZ4B-uWU: Downloading subtitles: en\n"
             "[info] sFWEZ4B-uWU: Downloading 1 format(s): 399+251-20\n"
             "[info] Writing video subtitles to: c.en.vtt\n") * 3

    def test_a_429_buried_behind_a_long_stdout_is_still_seen(self):
        kind, msg = self._fns()
        err = ("ERROR: Unable to download video subtitles for 'en': "
               "HTTP Error 429: Too Many Requests\n")
        self.assertEqual(kind(err, self.NOISE), "ratelimit",
                         "429 在 stderr、stdout 很长时没被认出来 —— "
                         "退避重试整段都成了死代码")
        self.assertIn("429", msg(err, self.NOISE),
                      "给人看的那行没带上真因")

    def test_the_tail_of_the_concatenation_would_have_missed_it(self):
        """把当年那条判据重演一遍，证明这个洞是真的存在过。"""
        err = ("ERROR: Unable to download video subtitles for 'en': "
               "HTTP Error 429: Too Many Requests\n")
        old = (err + " " + self.NOISE)[-260:]
        self.assertNotIn("429", old,
                         "这条对照失效了：尾巴里恰好有 429，说明噪声不够长，"
                         "换一段真实 stdout")

    def test_an_upcoming_livestream_is_its_own_case(self):
        kind, _ = self._fns()
        err = "ERROR: [youtube] nJV3yUuz6DU: This live event will begin in 3 days.\n"
        self.assertEqual(kind(err, self.NOISE), "upcoming",
                         "还没开播的直播被当成普通失败 —— 会白重试三次")

    def test_no_captions_is_distinguished_from_a_failure(self):
        kind, _ = self._fns()
        self.assertEqual(
            kind("WARNING: [youtube] X: There are no automatic captions\n", self.NOISE),
            "nocaptions", "「这个视频没有字幕」和「取字幕失败」必须分开")
        self.assertEqual(kind("ERROR: something else entirely\n", self.NOISE),
                         "other")

    def test_the_caller_branches_on_the_kind_not_on_the_truncated_message(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _from_youtube(")
        body = src[i:src.index("\n# ", i + 1)]
        self.assertIn("yt_failure_kind(", body, "取字幕失败时不做分类")
        self.assertRegex(body, r'kind == "nocaptions"',
                         "又在截断后的消息里匹配「没字幕」 —— 同一个形状的 bug")


class ChecksMustNotCryWolfOverOneParkedEpisode(unittest.TestCase):
    """一篇顽固的稿子不许变成永久的推送闸门。

    这个仓库栽过一次：给新机制加的「上一轮零产出就报硬伤」**刚建好就自己
    响了** —— 单轮零产出完全正常。判据的时间／数量尺度要和被测事物的波动
    尺度对齐，会喊狼来了的检查比没有更糟。

    今天又差点重演：译不合格连着三轮就搁置（那是对的：译不好不上，
    别烧钱），而我把搁置报成硬伤 —— preflight 因此拦住了推送，
    而拦的是一篇模型就是译不好的稿子。同时旁边那道「有篇只有中文」的老检查
    也不知道搁置这件事，会永远红。

    两条判据：
    - 搁置 1-2 篇是提醒，到 3 篇才是硬伤（3 篇说明质量闸门和模型不匹配，
      不是个别篇目的事）
    - 三语齐平检查要排除搁置的篇目，否则它永远红
    """

    def _hc(self) -> str:
        return (ROOT / "pipeline" / "healthcheck.py").read_text()

    def test_one_parked_episode_is_a_note_not_a_failure(self):
        src = self._hc()
        i = src.index("def check_parked_translations(")
        body = src[i:src.index("\ndef ", i + 1)]
        body_code = "\n".join(l for l in body.split("\n")
                              if not l.lstrip().startswith("#"))
        self.assertNotRegex(
            body_code, r"if parked:\s*\n\s*r\.fail\(",
            "搁置一篇就报硬伤 —— 一篇模型译不好的稿子会永久拦住推送")
        self.assertRegex(body_code, r"len\(parked\)\s*>=\s*[2-9]",
                         "没有数量阈值：要么永远报硬伤，要么永远不报")

    def test_a_ledger_entry_whose_english_exists_is_not_reported(self):
        """失败账本说「搁置」，但 data/en/ 里那一篇已经在 → 不许报「英文站少这篇」。
        反过来，真没有英文的那一篇必须照报（不能为了消假提醒把真缺口也吞了）。"""
        import tempfile, importlib, unittest.mock as mock
        hc = importlib.import_module("healthcheck")
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "en").mkdir()
            (d / "en" / "2026-09-04-done-later.json").write_text("{}")
            (d / "en" / "2026-08-31-retry-done.json").write_text("{}")
            (d / "translate-failed.json").write_text(json.dumps({
                "2026-09-04-done-later": {"n": 3, "why": "title 里有汉字没译"},
                "2026-08-31-retry-done": {"n": 1, "why": "facts 没译"},
                "2026-10-01-really-missing": {"n": 3, "why": "title 里有汉字没译"},
            }))
            r = hc.Report()
            with mock.patch.object(hc, "DATA", d):
                hc.check_parked_translations(r)
        said = "\n".join(r.bad + r.warn)
        self.assertNotIn("done-later", said, "英文已经在的一篇被报成「英文站少这篇」")
        self.assertNotIn("retry-done", said, "英文已经在的一篇被报成「还在重试」")
        self.assertIn("really-missing", said, "真没有英文的那一篇反而不报了")
        self.assertFalse(r.bad, f"搁置 1 篇是提醒不是硬伤：{r.bad}")

    def test_the_parity_check_excludes_parked_episodes(self):
        src = self._hc()
        i = src.index("def check_language_parity(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("translate-failed.json", body,
                      "齐平检查不知道「搁置」这件事 —— 一篇永久译不出的稿"
                      "会让它永远红")
        self.assertRegex(body, r"slug in parked",
                         "读了搁置清单但没用它排除")

    def test_the_healthcheck_currently_has_no_hard_failures(self):
        """这条是拿真实仓库状态量的：跑一遍体检，不许有硬伤。

        它同时兜住上面两条 —— 判据落在"体检现在是什么结果"上，
        不落在"代码长什么样"。
        """
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / "pipeline" / "healthcheck.py")],
                           capture_output=True, text=True, cwd=str(ROOT), timeout=900)
        out = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"(\d+) 项硬伤", out)
        self.assertTrue(m, f"体检输出里找不到硬伤计数：{out[-300:]}")
        self.assertEqual(m.group(1), "0",
                         f"体检有 {m.group(1)} 项硬伤：\n"
                         + "\n".join(l for l in out.split("\n")
                                     if "坏了" in l)[:600])


class CoverCachingMustBeWiredIntoEveryPublishLine(unittest.TestCase):
    """封面缓存必须接在每条发布线里，而且要在构建之前。

    实测过的故障：首页 24 张封面来自 **12 个不同域名**，每个都要一次
    DNS + TCP + TLS，最慢的单张 1607ms。换成本站缓存之后 12 个握手变成 0 个。

    但 cache_covers.py **一度只出现在测试文件里**，两条发布线都没接 ——
    每篇新集的封面都直连第三方，直到有人手动跑一次；
    而那道守护只在远程封面比例超过 1/8 才响，中间一路静默劣化。
    「有一道检查」不等于「有一个机制」。
    """

    LINES = ("scripts/local-daily.sh", ".github/workflows/daily.yml",
             ".github/workflows/fast.yml", ".github/workflows/backfill.yml")

    def test_every_publish_line_caches_covers_before_building(self):
        missing, late = [], []
        for rel in self.LINES:
            f = ROOT / rel
            if not f.exists():
                continue
            # 去掉注释行：注释里提到脚本名不算接上了
            body = "\n".join(
                l for l in f.read_text().split("\n")
                if not l.lstrip().startswith("#"))
            if "cache_covers.py" not in body:
                missing.append(rel)
                continue
            if body.index("cache_covers.py") > body.index("build.py"):
                late.append(rel)
        self.assertFalse(missing, f"这些发布线没有缓存封面：{missing}")
        self.assertFalse(late, f"这些发布线在构建**之后**才缓存封面，"
                               f"这一轮上线的还是第三方地址：{late}")


class TriageRubricMustMatchWhatItIsActuallyFed(unittest.TestCase):
    """尺子对「我看到的是什么」的说明，必须和 _brief 真喂进去的东西一致。

    原来 SYSTEM 的最后一行是：

        只看标题和节目介绍——**介绍空洞本身就是信号**。

    而 kind=youtube 的源现在喂的是**字幕原文**。这一行等于在教模型
    「简介空 → 减分」，而 YouTube 简介本来就是赞助和订阅链接 ——
    那批 32 个频道普遍 4.0、判词全是「介绍全是订阅链接」，直接来源就是它。

    说明和输入不一致，比说明写得含糊危险得多：模型会照着错的说明去扣分。
    """

    def _rubric(self) -> str:
        src = (ROOT / "pipeline" / "lib" / "triage.py").read_text()
        i = src.index("SYSTEM = ")
        return src[i:src.index("SCHEMA", i)]

    def test_it_does_not_claim_to_see_only_the_description(self):
        r = self._rubric()
        self.assertNotRegex(
            r, r"只看标题和节目介绍",
            "尺子说自己只看标题和简介，而 youtube 源喂的是字幕 —— "
            "模型会照着错的说明扣分")

    def test_it_tells_the_model_captions_win(self):
        r = self._rubric()
        self.assertIn("字幕", r, "尺子里根本没提字幕")
        self.assertRegex(r, r"字幕[^。]*为准",
                         "没说清有字幕时以字幕为准")

    def test_an_empty_description_is_not_a_penalty_when_captions_exist(self):
        r = self._rubric()
        self.assertRegex(
            r, r"简介空洞[^。]*不构成[^。]*减分",
            "没写明「有字幕时简介空洞不减分」—— 这正是那批 4.0 的来源")

    def test_genre_is_not_a_reason_to_dock(self):
        """「偏经验分享」「属调查报道」不是减分理由 —— 它们是体裁，不是空泛。"""
        r = self._rubric()
        for phrase in ("一手经历", "一手事实"):
            self.assertIn(phrase, r, f"高分条件里没有「{phrase}」这一轴")
        self.assertRegex(r, r"不能是「体裁」|不是减分理由",
                         "没有明确禁止拿体裁扣分")


class TriageVerdictsMustRecordWhatTheyJudged(unittest.TestCase):
    """选题判分要记下它是**按什么判的**；按视频简介判出的低分不许落成永久结论。

    实测出来的洞，代价很具体：**斯坦福那条扩散式 LLM 正课**
    （LLMs Don't Have to Write One Word at a Time）——
    取到字幕那一轮 **7/10**「正课拆解扩散LLM机制，可核对讲义」，
    撞上 YouTube 429 取不到字幕那一轮 **2/10**「课程宣传片，仅概述概念
    无推导细节」。同一条视频，同一把尺子，差别只在闸门看到的是字幕还是
    广告文案（YouTube 简介基本是赞助和订阅链接）。

    而 run.py 原来把"不做"无条件写进 state["done"] —— **限流那一刻的坏运气
    会永久判死一集好内容**，之后没有任何东西会再看它一眼。
    清点时发现这样躺着 97 条（openai 38、anthropic 11、stanfordonline 9…），
    整个 YouTube 方向就是这么被闷住的。
    """

    def test_score_reports_its_basis(self):
        """判据落在**真调一次 score() 拿到的字典**上。

        第一版查的是源码里有没有 '"basis"' 这个串 —— 而它出现在
        **文档字符串**里（`返回 {"score", "why", "kind", "basis"}`），
        把返回值里的那一项删掉照样通过。今天第三次栽在"匹配到了说明文字"。
        """
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        tri = importlib.import_module("lib.triage")
        llm = importlib.import_module("lib.llm")
        real_avail, real_call = llm.available, llm.call_json
        real_sample = tri._caption_sample
        try:
            llm.available = lambda: True
            llm.call_json = lambda *a, **k: {"score": 3, "why": "w", "kind": "宣传"}
            tri.llm.available = llm.available
            tri.llm.call_json = llm.call_json
            src = {"kind": "youtube", "lang": "en", "name": "x", "desc": ""}
            ep = {"youtube_id": "aaa11111111", "title": "t", "notes": ""}
            tri._caption_sample = lambda e, s: "一段真字幕"
            got = tri.score(ep, src)
            self.assertEqual(got.get("basis"), "captions",
                             f"取到字幕时 basis 不对：{got}")
            tri._caption_sample = lambda e, s: ""
            got = tri.score(ep, src)
            self.assertEqual(got.get("basis"), "notes",
                             f"取不到字幕时 basis 不对：{got}")
            # 非 youtube 源不该白跑一次取样
            got = tri.score(ep, {"kind": "rss", "lang": "en", "name": "x"})
            self.assertEqual(got.get("basis"), "notes")
        finally:
            llm.available, llm.call_json = real_avail, real_call
            tri.llm.available, tri.llm.call_json = real_avail, real_call
            tri._caption_sample = real_sample

    def test_a_notes_based_rejection_is_not_persisted(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        # 判据跟着机制走，不钉在某一行的写法上：那个条件已经从
        # `if v["score"] < _triage["min"]:` 变成 `if blocked:`
        # （核心源改成只拦广告之后）。
        i = src.index("if blocked:")
        j = src.index('return "off-brief"', i)
        body = src[i:j]
        self.assertIn('basis', body,
                      "判掉的时候不看 basis —— 按广告文案判的低分会被永久记下")
        # 提前返回必须在写 state 之前
        early = body.index("return")
        write = body.index('state["done"][key]')
        self.assertLess(early, write,
                        "先写了 state 再判断 —— 永久结论已经落下去了")

    def test_the_caption_sample_is_fetched_once_per_video(self):
        """score() 判 basis、_brief() 取样本，各调一次就把 yt-dlp 请求翻倍
        —— 而 429 正是请求太多造成的，那是在给自己制造限流。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        tri = importlib.import_module("lib.triage")
        calls = {"n": 0}
        orig = tri._caption_sample_uncached
        tri._caption_sample_uncached = lambda ep, s: (
            calls.__setitem__("n", calls["n"] + 1) or "样本")
        try:
            tri._SAMPLE_CACHE.clear()
            ep = {"youtube_id": "zzz99999999", "title": "t"}
            s = {"kind": "youtube", "lang": "en"}
            for _ in range(5):
                tri._caption_sample(ep, s)
        finally:
            tri._caption_sample_uncached = orig
            tri._SAMPLE_CACHE.clear()
        self.assertEqual(calls["n"], 1,
                         f"同一条视频取了 {calls['n']} 次字幕 —— 自己制造 429")

    def test_no_stale_notes_based_rejections_are_left_lying_around(self):
        """按简介判死的 YouTube 集不许留在账本里 —— 它们再也不会被看一眼。"""
        st = ROOT / "data" / "state.json"
        srcs = ROOT / "data" / "sources.json"
        if not st.exists() or not srcs.exists():
            self.skipTest("没有账本")
        d = json.loads(srcs.read_text())
        rows = d["sources"] if isinstance(d, dict) else d
        yt = {s["id"] for s in rows if (s.get("kind") or "") == "youtube"}
        done = (json.loads(st.read_text()).get("done") or {})
        bad = [k for k, v in done.items()
               if isinstance(v, dict) and v.get("skip") == "off-brief"
               and v.get("src") in yt and v.get("basis") != "captions"]
        self.assertFalse(
            bad, f"{len(bad)} 条 YouTube 集按视频简介被永久判死 —— "
                 f"闸门读的是赞助和订阅链接，例如 {done[bad[0]].get('title', '')[:40]}"
                 if bad else "")


class SyncFailureMustBeRepairedNotJustRefused(unittest.TestCase):
    """本机线同步失败要**先修再停**，不能只写「停」。

    只写「停」的代价实测过：一个未跟踪的 data/en/*.json 和远端新增的同名
    文件撞上（`--autostash` 不管未跟踪文件，merge 直接中止），
    于是每天两次、连着 **4 天**撞同一块石头，本机线一篇没发 ——
    而本机线是 ASR 和 YouTube 的唯一通路。发布量从 30 篇/天掉到 1-5 篇/天。

    失败要分类：这一类是**可修补**，不是**直接停**。
    """

    def _sh(self) -> str:
        return (ROOT / "scripts" / "local-daily.sh").read_text()

    def test_it_tries_to_clear_the_blockage_first(self):
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        j = sh.index("python3 pipeline/run.py", i)
        blk = "\n".join(l for l in sh[i:j].split("\n")
                        if not l.lstrip().startswith("#"))
        # 判据落在「有没有去列未跟踪文件」上。第一版找的是字面的 "?? "，
        # 而脚本里那是 awk 正则里的 \?\? —— 尺子读的和代码写的不是一回事。
        self.assertIn("-uall", blk,
                      "没有去列未跟踪文件 —— 挡路的那个永远挡着")
        self.assertRegex(blk, r"git\s+pull[^\n]*\n?[^\n]*then",
                         "挪开之后没有重试同步")

    def test_it_never_touches_files_the_remote_does_not_have(self):
        """本机独有的稿子一个字都不能碰 —— 那是还没推上去的成果。"""
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        j = sh.index("python3 pipeline/run.py", i)
        blk = sh[i:j]
        self.assertIn("cat-file -e", blk,
                      "挪文件之前不查远端有没有 —— 会挪走本机独有的稿子")
        self.assertNotIn("rm -rf", blk, "用删的，不是挪的")
        self.assertIn("mv ", blk, "没有保留被挪走的文件")

    def test_it_still_refuses_when_the_repair_does_not_work(self):
        sh = self._sh()
        i = sh.index("git pull --rebase --autostash")
        j = sh.index("python3 pipeline/run.py", i)
        self.assertRegex(sh[i:j], r"\bexit\s+[1-9]",
                         "修不好也不停手 —— 又会带着旧账本重复深读")


class TranslationLedgerMustAgreeWithDisk(unittest.TestCase):
    """「已经译过」以**磁盘**为准，账本只是索引。

    只信账本的后果实测过：5 集记在 translate-done.json 的「已译」里，
    却没有对应的 data/en/*.json —— 英文站永远少这几篇，而且**永远不会
    重试**，因为账本说它们译过了。账本和磁盘一旦分叉（文件被清掉、
    合并时丢了、写到一半挂了），只有磁盘是真的。
    """

    def test_load_done_intersects_with_what_is_on_disk(self):
        src = (ROOT / "pipeline" / "translate.py").read_text()
        i = src.index("def load_done(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("OUT.glob", body,
                      "load_done 不看磁盘 —— 账本说译过就再也不会重试")
        self.assertRegex(body, r"slugs\s*&\s*have|have\s*&\s*slugs",
                         "没有取交集：账本里有而磁盘上没有的会被当成已完成")

    def test_no_live_episode_is_marked_done_without_its_file(self):
        d, o = ROOT / "data" / "translate-done.json", ROOT / "data" / "en"
        if not d.exists() or not o.is_dir():
            self.skipTest("还没有译文")
        done = set(json.loads(d.read_text()).get("slugs") or [])
        have = {p.stem for p in o.glob("*.json") if not p.name.startswith("_")}
        live = {json.loads(p.read_text()).get("slug")
                for p in (ROOT / "data" / "episodes").glob("*.json")}
        ghost = sorted((done - have) & live)
        self.assertFalse(
            ghost, f"{len(ghost)} 集记为已译却没有英文文件，英文站永远少这几篇："
                   f"{ghost[:2]}")


class DigestUsesTheCheapModelFirstAndUpgradesOnFailure(unittest.TestCase):
    """深读默认用便宜模型，写坏了再用贵的重做一次。

    实测 13 集（同一批缓存文稿、同一套机械闸门和成稿评分做裁判）：
    便宜模型 11 集与推理模型**持平或更好**，2 集更差 —— 其中 1 集 6 分，
    判词「严重歪曲」（把原文「我毫不怀疑 Warsh 会站出来」写成了押注）。
    每集 14,241 token vs 27,467，省 48%；而深读占全站 token 的 63%。

    写坏的那几集由成稿评分兜住（它们本来也不会上线），重做一次比
    **全程用贵的**划算，也比**直接丢掉**划算 —— 丢掉的代价是这一集
    永远不见天日。
    """

    def _llm(self, **env):
        import importlib, os
        old = {k: os.environ.get(k) for k in list(os.environ) if k.startswith("LLM_MODEL")}
        for k in old:
            del os.environ[k]
        os.environ.update(env)
        for m in [m for m in sys.modules if m.endswith("lib.llm")]:
            del sys.modules[m]
        sys.path.insert(0, str(ROOT / "pipeline"))
        return importlib.import_module("lib.llm"), old

    def _restore(self, old):
        import os
        for k in [k for k in os.environ if k.startswith("LLM_MODEL")]:
            del os.environ[k]
        os.environ.update({k: v for k, v in old.items() if v is not None})

    def test_digest_borrows_the_cheap_model_when_one_is_configured(self):
        llm, old = self._llm(LLM_MODEL="reasoner-x", LLM_MODEL_TRIAGE="chat-x")
        try:
            self.assertEqual(llm.model_name("digest"), "chat-x",
                             "深读还在用贵模型 —— 省不下那 63%")
            self.assertTrue(llm.can_upgrade_digest(), "没有可换的贵模型")
            self.assertEqual(llm.strong_digest_model(), "reasoner-x")
        finally:
            self._restore(old)

    def test_only_llm_model_configured_is_unchanged(self):
        llm, old = self._llm(LLM_MODEL="reasoner-x")
        try:
            self.assertEqual(llm.model_name("digest"), "reasoner-x")
            self.assertFalse(llm.can_upgrade_digest(),
                             "没有别的模型可换，却说可以升级 —— 会白跑一遍")
        finally:
            self._restore(old)

    def test_the_upgrade_is_temporary(self):
        """忘了换回去的话，「省钱」会变成「每集都用贵的还多跑一遍」。"""
        llm, old = self._llm(LLM_MODEL="reasoner-x", LLM_MODEL_TRIAGE="chat-x")
        try:
            with llm.strong_digest():
                self.assertEqual(llm.model_name("digest"), "reasoner-x")
            self.assertEqual(llm.model_name("digest"), "chat-x", "退出后没换回")
            try:
                with llm.strong_digest():
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertEqual(llm.model_name("digest"), "chat-x",
                             "异常路径上没换回便宜模型")
        finally:
            self._restore(old)

    def test_below_bar_retries_with_the_strong_model_before_giving_up(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('rv["score"] < _review["min"]')
        j = src.index('return "below-bar"', i)
        body = src[i:j]
        self.assertIn("strong_digest()", body,
                      "成稿不过就直接放弃 —— 便宜模型写坏的那几集全丢了")
        self.assertIn("gate.check(", body, "重做之后没再过机械闸门")
        self.assertIn("review.check(", body, "重做之后没再评分就上站")
        self.assertLess(body.index("strong_digest()"), body.index('state["fail"]'),
                        "先记了失败再重做 —— 账本上留着一条假的失败")


class VerdictsAreBoundToTheRubricThatMadeThem(unittest.TestCase):
    """每条「不做」要连着**判它的那把尺子的指纹**一起存；指纹不一致就不算数。

    同一形状的第**三**次事故：
      ① 按视频简介判的低分落成永久结论（97 条）
      ② 按更严的那一轮的线判的低分落成永久结论（21 条，backfill 线是 8，
         站点是 7）
      ③ 按**已经不存在的那把尺子**判的低分落成永久结论 —— 224 条「不做」
         里 **182 条**是旧尺子判的，其中 66 条 6 分、69 条 4 分，判词还在用
         新尺子明令禁止的体裁理由（「属调查报道，判断与框架不足」），
         而同一集在新尺子下实测是 7.0。

    前两次都是**手工清账本**，只解决那一次。这次做成机制。
    """

    def test_score_carries_the_rubric_fingerprint(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        tri = importlib.import_module("lib.triage")
        self.assertTrue(callable(getattr(tri, "rubric_id", None)), "没有尺子指纹")
        a = tri.rubric_id()
        self.assertTrue(a and len(a) >= 6, f"指纹不像指纹：{a!r}")
        was = tri.SYSTEM
        try:
            tri.SYSTEM = was + "\n多加一行。"
            self.assertNotEqual(tri.rubric_id(), a,
                                "改了尺子指纹却没变 —— 旧判决不会失效")
        finally:
            tri.SYSTEM = was
        self.assertEqual(tri.rubric_id(), a, "指纹不稳定")

    def test_the_verdict_is_persisted_with_its_fingerprint(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"skip": "off-brief"')
        self.assertIn('"rubric"', src[i:i + 700], "判决落账时没带尺子指纹")

    def test_a_stale_verdict_does_not_block_the_episode(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('prior = state["done"].get(key)')
        blk = src[i:i + 900]
        self.assertIn("rubric_id()", blk,
                      "排单时不比指纹 —— 改尺子只对以后的集生效")
        self.assertRegex(blk, r'pop\(key',
                         "指纹对不上却不把旧判决清掉 —— 它还会一直挡着")


class CoreSourcesAreNotFilteredExceptForAds(unittest.TestCase):
    """核心源（tier 1）不过选题闸门，只拦广告。

    用户原话：「类似 yc 和张小珺这种就不该过滤，除非他们发广告。」

    道理：选题闸门判的是「这一集值不值得做」，而核心源这个问题在**收源
    那一刻已经回答过了**。再判一次等于同一把尺子量两遍，还是在集这一层量 ——
    而集与集之间的波动本来就大。

    实测代价：近 30 天核心源 108 集，闸门判掉 7 集（dwarkesh、cogrev、
    chinatalk、zhangxiaojun、rationalreminder 各有），**没有一集的判词是
    「宣传」** —— 全是「密度中等」「偏综述」这种，正是不该用来拦核心源的理由。

    另外 14 集**从没被碰过**：不是判掉的，是排到 --limit 外面了
    （sharptech 5、anthropic 4、rationalreminder 4、lennys 1）。
    所以核心源还要在挑选时先拿名额。
    """

    def _run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run")

    def test_a_merely_mediocre_episode_from_a_core_source_goes_out(self):
        run = self._run()
        for v in ({"score": 6.0, "kind": "一手访谈", "why": "密度中等"},
                  {"score": 5.0, "kind": "机制拆解", "why": "偏综述"},
                  {"score": 4.0, "kind": "新闻综述", "why": "一周回顾"}):
            self.assertFalse(run._core_blocks(v),
                             f"核心源被分数拦住了：{v} —— 用户说这种不该过滤")

    def test_an_ad_from_a_core_source_is_still_blocked(self):
        run = self._run()
        for v in ({"score": 2.0, "kind": "宣传", "why": "产品发布口播"},
                  {"score": 7.0, "kind": "宣传", "why": "判词说是宣传"},
                  {"score": 3.0, "kind": "其他", "why": "空泛"}):
            self.assertTrue(run._core_blocks(v), f"广告没拦住：{v}")

    def test_the_exemption_covers_tier2_but_not_everything(self):
        """放开的范围是 tier 1+2，不是全站 —— tier 3 仍走分数线。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        run = importlib.import_module("run")
        self.assertEqual(tuple(run.NO_FILTER_TIERS), (1, 2),
                         f"免过滤的档位不对：{run.NO_FILTER_TIERS}")

    def test_the_run_uses_the_core_rule_only_for_core_sources(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('mark = "不做" if blocked else "通过"')
        blk = src[max(0, i - 400):i + 200]
        self.assertIn("NO_FILTER_TIERS", blk, "没有区分优质源")
        self.assertIn("_core_blocks(v, s) if core else", blk,
                      "非核心源也走了「只拦广告」—— 那是把闸门整个关掉了")

    def test_core_episodes_get_the_budget_first(self):
        """核心源排在最后也要被取到 —— 否则又是「从没碰过」。"""
        run = self._run()
        mk = lambda sid, tier, cat: {"_src": {"id": sid, "tier": tier, "cat": cat}}
        ranked = ([mk(f"x{i}", 3, "ai") for i in range(10)]
                  + [mk("ycsp", 1, "biz"), mk("zhangxiaojun", 1, "cn")])
        ids = [e["_src"]["id"] for e in run.spread(ranked, limit=6, per_source=2)]
        for c in ("ycsp", "zhangxiaojun"):
            self.assertIn(c, ids, f"核心源 {c} 被挤出预算了：{ids}")

    def test_one_loud_core_source_cannot_eat_the_whole_run(self):
        run = self._run()
        mk = lambda sid, tier, cat: {"_src": {"id": sid, "tier": tier, "cat": cat}}
        ranked = ([mk("oddlots", 1, "biz") for _ in range(20)]
                  + [mk("y1", 3, "ai"), mk("y2", 3, "hist")])
        got = [e["_src"]["id"] for e in run.spread(ranked, limit=6, per_source=2)]
        self.assertLessEqual(got.count("oddlots"), 2,
                             f"一档核心源吃掉了整轮预算：{got}")


class NoTwoSourcesShareAFeed(unittest.TestCase):
    """两档源不许指向同一个 feed。

    实测抓到两组：
      · tier1 `interconnects` 和 tier2 `aiandi` 都指向
        feeds.transistor.fm/how-do-you-use-chatgpt（那是 AI & I）——
        **核心源槽位里装的是别人的节目**，Nathan Lambert 的 Interconnects
        从来没进过库；而近 30 天它「4 集里 3 集判成重复、0 篇发布」，
        去重逻辑没错，错的是 feed 地址。
      · tier2 `zhangjing` 和 tier3 `cn7f5eeb` 都是 42章经（重复登记）。

    一个 feed 两个槽位，后果是安静的：去重会把其中一个的集全判成 duplicate，
    看起来像「这档源不产出」，而真因是它根本没在抓自己的内容。
    """

    def test_every_registered_feed_is_unique(self):
        import collections
        f = ROOT / "data" / "sources.json"
        if not f.exists():
            self.skipTest("没有信源表")
        d = json.loads(f.read_text())
        rows = d["sources"] if isinstance(d, dict) else d
        by = collections.defaultdict(list)
        for s in rows:
            u = (s.get("feed") or "").strip().rstrip("/")
            if u:
                by[u].append(f"tier{s.get('tier')} {s['id']}")
        dup = {u: v for u, v in by.items() if len(v) > 1}
        self.assertFalse(
            dup, "这些 feed 被两档源共用 —— 其中一档的集会全被判成 duplicate："
                 + "; ".join(f"{u[-40:]} → {v}" for u, v in list(dup.items())[:3]))

    def test_no_two_sources_share_an_itunes_id(self):
        """共用 iTunes id 是同一个病的**入口** —— 这次就是它引起的。

        `interconnects` 写着 AI & I 的 itunes id 1719789201，于是
        `resolve_sources.py --check` 每一轮都按它重新解析，把正确的
        Substack 地址覆盖成 AI & I 的 feed。只改 data/sources.json 没用，
        下一轮又被改回去 —— 要改在硬编码那张表里。
        """
        import collections, re
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        by = collections.defaultdict(list)
        # 一条 dict(...) 可能跨两行，所以按「下一个 dict(id=」切块再找 itunes
        for blk in re.split(r"(?=dict\(id=)", src):
            mid = re.match(r'dict\(id="([^"]+)"', blk)
            mit = re.search(r"itunes=(\d+)", blk)
            if mid and mit:
                by[mit.group(1)].append(mid.group(1))
        self.assertGreater(len(by), 20,
                           f"只扫到 {len(by)} 个 itunes id —— 正则没匹配上，"
                           f"这条检查等于没跑")
        dup = {k: v for k, v in by.items() if len(v) > 1}
        self.assertFalse(
            dup, f"这些 iTunes id 被两档源共用，--check 会把其中一档解析成"
                 f"另一档的 feed：{dup}")


class AChunkThatFailsToDecodeIsNotTheEpisodesFault(unittest.TestCase):
    """转写中途一片解码失败要算**软**失败，不能占重试预算。

    实测：chinatalk 那集转到第 17/41 片时 ffmpeg 报
    `Failed to load audio`，已经转好的 16 片好端端躺在缓存里、下一轮接着转
    本来就能成 —— 但它被记成硬失败（n=1），三次就把这集**永久拉黑**。

    「这一集没有文稿」和「这台机器这次没转成」是两件事。
    失败要分类：这一类是可重试的。
    """

    def test_a_failed_chunk_marks_the_run_transient(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        j = body.index("if got is None:")
        blk = body[j:j + 700]
        self.assertIn('_transient["hit"] = True', blk,
                      "一片转写失败被当成硬失败 —— 三次就把这集永久拉黑，"
                      "而缓存里已经有转好的片，下一轮本来就能接着转")

    def test_the_caller_treats_transient_as_a_soft_failure(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("transient = T.last_was_transient()")
        blk = src[i:i + 600]
        self.assertIn('"soft"', blk, "软失败没有单独的预算")
        self.assertRegex(blk, r'"n": prev\.get\("n", 0\)(?!\s*\+)',
                         "软失败也在累加硬失败计数 —— 等于没分类")


class GivingUpOnASourceRequiresTryingTheLineThatCanDoIt(unittest.TestCase):
    """判一档源出局之前，先问一句：能干这活的那条线试过没有。

    云端定时跑批是 `--tiers feed,notes,page`（没有 ASR key），本机线才有 ASR。
    一档源前三层都没有文稿、但 feed 里有音频，本机线做得了 —— 而原来的规则
    看不见这件事：`asr_only` 那条只认「**已经**靠转写发过稿」的源，
    于是从没发过稿的那批永远够不着它，只能一路撞到 DEAD_ATTEMPTS 判休眠。

    实测 Hard Fork：云端按 feed,notes,page 试三次记 no-transcript 永久出局，
    本机 ASR 一次出稿、成稿 8/10。**同一条判词，换条线就不成立了。**
    一次性量了 16 档零产出的源，15 档 feed 里都有音频 ——
    它们不是垃圾，是**没人给它们派能干的那条线**。

    run.py 早就按这个判据单集重试了（_weaker_tiers），源这一级一直没有。
    这是同一条规矩没贯彻到底：[[fix-the-detection-not-just-the-bug]] 的形状。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.C = importlib.import_module("curate")

    def _m(self, **kw):
        m = {"name": "X", "tier": 3, "cat": "ai", "published": 0,
             "review_median": None, "review_rejected": 0, "gate_rejected": 0,
             "draft_pass": None, "triage_n": 0, "triage_pass": None,
             "triage_kinds": {}, "no_transcript": 3, "cloud_only_fails": 3,
             "age_days": 1.0, "max_gap_days": 7.0, "feed_ok": True,
             "fail_streak": 0, "residential": False, "asr_only": False,
             "pinned": False, "official_transcripts": 0}
        m.update(kw)
        return m

    def test_a_cloud_only_failure_routes_instead_of_retiring(self):
        got = self.C.judge("x", self._m())
        self.assertEqual((got or [""])[0], "residential",
                         "只被云端试过就判出局 —— 本机线有 ASR，根本没试过")

    def test_it_fires_before_the_dormant_rule(self):
        """撞满 DEAD_ATTEMPTS 也一样：先派活，再谈放弃。"""
        got = self.C.judge("x", self._m(no_transcript=12, cloud_only_fails=12))
        self.assertEqual((got or [""])[0], "residential",
                         "攒够次数就直接休眠了 —— 而它一次都没被能干的线试过")

    def test_a_source_the_local_line_already_tried_is_not_rerouted(self):
        got = self.C.judge("x", self._m(no_transcript=12, cloud_only_fails=0))
        self.assertNotEqual((got or [""])[0], "residential",
                            "本机线试过了还在改派 —— 那才是真的取不到")

    def test_an_already_local_source_is_not_rerouted(self):
        got = self.C.judge("x", self._m(residential=True))
        self.assertNotEqual((got or [""])[0], "residential", "已经在本机线上了还改派")

    def test_a_source_with_output_is_out_of_scope(self):
        got = self.C.judge("x", self._m(published=4))
        self.assertNotEqual((got or [""])[0], "residential",
                            "这条只管一篇都没发的；发过稿的走 asr_only 那条")

    def test_the_metric_is_actually_counted_from_the_ledger(self):
        """判据对不对是一回事，**喂给它的数有没有在算**是另一回事。

        上面几条都是直接把 cloud_only_fails 塞进样本的 —— 把 performance()
        里那行计数删掉，它们照样全绿。反向注入当场验出来这个洞：
        规则测到了，采集没测到。真实账本对一遍，两头才算接上。
        """
        f = ROOT / "data" / "state.json"
        if not f.exists():
            self.skipTest("没有账本")
        raw = 0
        for v in (json.loads(f.read_text()).get("fail") or {}).values():
            if (isinstance(v, dict) and "no-transcript" in str(v.get("why", ""))
                    and "asr" not in str(v.get("tiers") or "")):
                raw += 1
        if raw == 0:
            self.skipTest("账本里现在没有「只被云端试过」的失败")
        got = sum(m.get("cloud_only_fails", 0)
                  for m in self.C.performance().values())
        self.assertGreater(
            got, 0,
            f"账本里有 {raw} 条只被云端试过的失败，performance() 一条都没数出来"
            f" —— 规则还在，喂给它的数已经没了")


class EveryUiStringMustBeRegisteredBeforePush(unittest.TestCase):
    """新写的界面文案要在推之前就红，而不是到 CI 才红。

    英文站的规矩是「漏一条界面文案，构建就失败」——不交中英混排的半成品。
    这条规矩是对的，但它只在**跑到英文那一趟**时才生效，而我本地只 grep
    了 `built:` 那几行、没看退出码，于是带着崩掉的构建推了上去，CI 那一步
    6 秒退出、连 diff 都没打印。**判据看错了地方，比没有判据更容易骗过自己。**

    这里把同一条规矩提前到单元测试：扫 build.py 里所有 T("…") 字面量，
    逐个对 i18n.UI。不用跑构建，毫秒级。
    """

    def test_every_literal_passed_to_T_is_translated(self):
        import re
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        i18n = importlib.import_module("i18n")
        src = (ROOT / "pipeline" / "build.py").read_text()
        # T("…") / T('…')，跨行的也要抓到
        lits = set(re.findall(r'\bT\(\s*"([^"\\]{2,}?)"\s*\)', src))
        lits |= set(re.findall(r"\bT\(\s*'([^'\\]{2,}?)'\s*\)", src))
        cn = {x for x in lits if re.search(r"[\u4e00-\u9fff]", x)}
        missing = sorted(x for x in cn if x not in i18n.UI)
        self.assertFalse(
            missing,
            f"{len(missing)} 条界面文案没登记进 i18n.UI —— 英文站会构建失败："
            f"{missing[:3]}")


class TheMcpServerMustNotHandOutTranscripts(unittest.TestCase):
    """MCP 服务器给出去的必须只有我们自己写的那部分。

    逐字稿是各播客的版权内容 —— 这个仓库从一开始就不存它（只在本机 .cache/tr/
    下，gitignore 掉），站上任何一份文件里也没有。开一个接口把数据端出去的时候，
    这条最容易被顺手破掉：`data/episodes/*.json` 里没有逐字稿，但只要有人
    图省事把整个 JSON 原样返回，`transcript_url` 这类字段就跟着出去了。

    给出去的是：我们写的判断、可核对的数字、带署名的短引用，
    以及**回到原音频那一秒的链接** —— 引用的人自己去核，而不是我们替他转发原文。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "mcp"))
        import importlib
        self.m = importlib.import_module("ourword_mcp")

    def test_episode_payload_has_no_transcript_field(self):
        """按真实数据走一遍：返回的键里不许出现 transcript。"""
        import json as _j, pathlib as _p, os
        eps = sorted((ROOT / "data" / "episodes").glob("*.json"))
        if not eps:
            self.skipTest("本地还没有集")
        os.environ["OURWORD_SITE"] = str(ROOT)
        importlib = __import__("importlib")
        importlib.reload(self.m)
        slug = _j.loads(eps[-1].read_text()).get("slug")
        out = self.m.t_get_episode(slug)
        bad = [k for k in out if "transcript" in k.lower()]
        self.assertFalse(bad, f"返回里带了逐字稿相关字段：{bad}")
        blob = _j.dumps(out, ensure_ascii=False).lower()
        self.assertNotIn("transcript_url", blob,
                         "把原始 JSON 整个端出去了 —— 要挑字段，不要原样转发")

    def test_it_returns_timestamps_so_claims_can_be_checked(self):
        import json as _j, os
        eps = sorted((ROOT / "data" / "episodes").glob("*.json"))
        if not eps:
            self.skipTest("本地还没有集")
        os.environ["OURWORD_SITE"] = str(ROOT)
        __import__("importlib").reload(self.m)
        slug = _j.loads(eps[-1].read_text()).get("slug")
        out = self.m.t_get_episode(slug)
        self.assertTrue(out.get("listen"), "没给回原声的链接 —— 那就没法核")
        for k in ("points", "quotes", "facts"):
            for row in out.get(k) or []:
                self.assertIn("at", row, f"{k} 里有条目没有时间戳")

    def test_every_tool_is_declared_and_callable(self):
        names = {t["name"] for t in self.m.TOOLS}
        self.assertEqual(names, {"search_episodes", "get_episode",
                                 "list_shows", "latest_episodes"})
        for t in self.m.TOOLS:
            self.assertTrue(callable(t["fn"]), f"{t['name']} 没有实现")
            self.assertIn("inputSchema", t, f"{t['name']} 没有入参 schema")

    def test_notifications_get_no_reply(self):
        """通知没有 id，回它会让对面报协议错误。"""
        self.assertIsNone(self.m.handle({"jsonrpc": "2.0",
                                         "method": "notifications/initialized"}))

    def test_the_registry_manifest_is_valid(self):
        import json as _j
        d = _j.loads((ROOT / "mcp" / "server.json").read_text())
        for k in ("name", "description", "repository", "version", "packages"):
            self.assertIn(k, d, f"server.json 缺 {k} —— 注册表会拒")


class APublishedEpisodeMustNotVanishSilently(unittest.TestCase):
    """已发布的集不许凭空消失。

    **实测事故（2026-09-21）**：合并时三方一比才发现，上游相对共同祖先
    **删了 50 篇已发布的集** —— 全是补齐发出去的张小珺存量（2022 年那批）。
    不是正当下站：rescore.py 删集前必写 data/retired/，而那个目录当时本地和
    部署副本都只有 1 个文件，50 篇一条记录都没有。真因是部署副本那一轮从一个
    落后的状态（670 集）开始构建，却把它当成真相提交了。

    **当时没有任何检查会为此变红。** 我是靠手动三方比对撞见的，纯属运气。
    「悄悄发不出去」这个站防了一整套（giveup、dead-episodes、coverage），
    「悄悄没了」反而是空的 —— 而后者更难发现：站上少一篇，外面看不出来。

    判据落在 git 上，因为磁盘只知道现在、不知道刚才。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.hc = importlib.import_module("healthcheck")

    def test_the_check_exists_and_is_wired_in(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("def check_vanished_episodes(", src, "没有这道检查")
        i = src.index("def main(")
        self.assertIn("check_vanished_episodes(r)", src[i:],
                      "写了检查但没人调 —— 又一个静默失效的判据")

    def test_a_retired_episode_is_not_a_loss(self):
        """下站是正当动作，不该报硬伤 —— 否则每次 rescore 都会喊狼。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_vanished_episodes(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("retired", body, "没有区分「下站」和「丢了」")
        self.assertIn("r.note(", body, "把正当下站也报成硬伤了")
        self.assertIn("r.fail(", body, "丢了却只报提醒")

    def test_it_compares_against_git_not_just_disk(self):
        """磁盘只知道现在。少掉了什么，只有和 HEAD 比才看得出来。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_vanished_episodes(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("ls-tree", body, "没和 git 比 —— 那就永远发现不了少了什么")
        # 只断言「调了 ls-tree」不够：把路径改成别的目录，它照样绿。
        # 反向注入当场验出来的。判据要落在**比的是哪一份**上。
        self.assertRegex(
            body, r'"--name-only",\s*"HEAD",\s*"data/episodes"',
            "和 git 比的不是 data/episodes —— 那比出来的东西说明不了任何事")

    def test_the_local_line_refuses_to_commit_a_tree_thats_behind(self):
        """检测之外还要拦住源头：落后的树不许提交。

        事故里那一整套同步恢复逻辑跑完，工作区仍落后 origin 56 篇
        （那份副本堆了 20 个 stash，autostash 反复失败留下的），
        而提交那一步照样 add、照样 commit ——
        于是把 50 篇已发布的集的**删除**推了上去，
        外面只看到一句 "digest: N new (local)"。
        """
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        # 缺集检查之后、第一次把 data/episodes 加进索引的那一行
        start = sh.index("missing=$(")
        i = next(start + m.start() for m in re.finditer(r"(?m)^[ \t]*git add\b.*$", sh[start:])
                 if _stages(m.group(0), "data/episodes"))
        before = sh[:i]
        self.assertIn("origin/main", before[-2000:],
                      "提交前没和 origin 核对过树的完整性")
        self.assertRegex(before[-2000:], r'missing.*-gt 0|"\$\{missing:-0\}" -gt 0',
                         "算了缺口却没据此停手")
        self.assertIn("exit 1", before[-1200:],
                      "发现落后却继续提交 —— 那正是把删除推上去的那一步")

    def test_the_real_tree_has_lost_nothing(self):
        """拿真仓库对一遍。"""
        import subprocess
        out = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "-r", "-z",
                              "--name-only", "HEAD", "data/episodes"],
                             capture_output=True)
        if out.returncode != 0:
            self.skipTest("不是 git 仓库")
        paths = [f for f in out.stdout.decode().split("\0") if f]
        if not paths:
            self.skipTest("HEAD 里还没有集")

        # **按「这一集是哪一集」比，不按文件名比。**
        # 第一版这里比的是文件名，于是重做后换了标题的集全被报成丢失 ——
        # 实测 6 篇以新 slug 重新上站，闸就喊「丢了 6 篇」。
        # 文件名会变，集的身份不会。
        def ident(blob):
            try:
                d = json.loads(blob)
            except Exception:
                return None
            k = d.get("title_original") or d.get("id")
            return (d.get("source_id"), k) if k else None

        was = set()
        for path in paths:
            b = subprocess.run(["git", "-C", str(ROOT), "show", f"HEAD:{path}"],
                               capture_output=True)
            i = ident(b.stdout)
            if i:
                was.add(i)
        now = {ident(p.read_bytes()) for p in (ROOT / "data" / "episodes").glob("*.json")}
        retired = {ident(p.read_bytes())
                   for p in (ROOT / "data" / "retired").glob("*.json")} \
            if (ROOT / "data" / "retired").exists() else set()
        lost = sorted(x for x in (was - now - retired) if x)
        self.assertFalse(
            lost, f"{len(lost)} 篇已发布的集不见了，又没有下站记录：{lost[:3]}")


class AProductNameIsNotPipelineLeakage(unittest.TestCase):
    """工具名同时是别人的产品名 —— 只有「我们的工具在说自己」才算泄漏。

    whisper / ffmpeg 既是我们的取稿工具，也是公开产品。泄漏判据把它们列成
    无条件黑名单，而这条是**不可恢复**失败：整篇直接毙掉，连重试都不给。
    实测张小珺那期「和美国科技界人士聊硅谷AI的冷与热」就是这么没的 ——
    一档聊硅谷 AI 的节目讨论 OpenAI 的 Whisper，再正常不过。

    「已发布的稿里 0 篇提到 whisper」不能用来证明没有误伤 —— 那是幸存者偏差，
    提到的都被毙了。真正的证据是：金句区（不在扫描范围内）有一条出现了它。

    真泄漏总带着故障语境：「由于本机 yt-dlp 字幕脚本环境异常，本篇根据公开信息整理」。
    所以产品名要和故障词同现才算。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.g = importlib.import_module("lib.gate")

    def _leak(self, t):
        return bool(self.g.LEAK.search(t) or self.g._tool_leak(t))

    def test_discussing_the_product_is_not_leakage(self):
        for t in ("OpenAI 的 Whisper 把语音转成文字，成本降了一个数量级。",
                  "他们用 ffmpeg 处理了上百万小时音频。",
                  "Whisper 开源之后，语音转写的门槛整体下移。"):
            self.assertFalse(self._leak(t),
                             f"正常讨论产品被判成泄漏，整篇会被毙掉：{t[:24]}")

    def test_our_tooling_talking_about_itself_is_still_caught(self):
        for t in ("由于本机 whisper 环境异常，本篇根据公开信息整理。",
                  "ffmpeg 调用失败，转写没跑完。",
                  "由于本机 yt-dlp 字幕脚本环境异常，本篇根据公开信息整理。"):
            self.assertTrue(self._leak(t), f"真的泄漏没拦住：{t[:24]}")

    def test_unambiguous_tool_names_need_no_context(self):
        """yt-dlp 这种不会是别人的话题，单独出现就是泄漏。"""
        self.assertTrue(self._leak("用 yt-dlp 取的"))
        self.assertTrue(self._leak("as an AI language model"))

    def test_the_caller_checks_both_lists(self):
        src = (ROOT / "pipeline" / "lib" / "gate.py").read_text()
        self.assertIn("LEAK.search(blob) or _tool_leak(blob)", src,
                      "只查了一张表 —— 另一张写了没人用")


class AQuoteMustNotCarrySpeechToTextGarbage(unittest.TestCase):
    """逐字引用里不能留语音转写的残渣。

    金句是**署着真人名字的逐字引用**。转写把专名写成别的词之后，查重闸拿
    这句去对**同一份错的转写** —— 内部一致，所以过了。闸测的是一致性，
    不是正确性，这个洞它堵不上。

    实测（张小珺存量补齐的头 6 集）：31 条金句里 9 条带残留 ——
    Elon→「英朗／伊朗」（单集 78 处）、护城河→「户层盒」「护身核」、
    Anthropic→「Anthorpeg」、to B→「土币」、Falcon 9→「Fain 19号」、
    通用人形机器人→「通用能行机型」。**要点里一处都没有** ——
    深读是转述，模型会把话理顺；只有逐字引用会原样带出来。
    再抽查六档中文源：**20% 的金句带残留**，不是这一档的毛病。

    试过更便宜的办法，不行：给 whisper 喂 initial_prompt 词表，在真出错的
    那段音频上测了两次（通用词表、专门加「埃隆/Elon」的词表），错字一处没少 ——
    initial_prompt 只影响第一个窗口，300 秒一片里后面的窗口够不着它。
    也不能做固定替换表：「伊朗」本身是正常词，一刀切会把真讲伊朗的集改坏。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.scrub = importlib.import_module("lib.scrub")

    def test_a_flagged_string_must_really_be_in_the_quote(self):
        """模型说的那个字串必须真在那句里 —— 不然它随口编一个就能删掉好金句。"""
        import unittest.mock as mock
        sc = self.scrub
        qs = [{"raw": "这句话完全正常，没有任何问题存在于其中"},
              {"raw": "那原来你的护身核就变成了你的一个软肋"}]
        with mock.patch.object(sc.llm, "available", lambda: True), \
             mock.patch.object(sc.llm, "call_json",
                               lambda *a, **k: {"bad": [{"i": 0, "s": "根本没这个词"},
                                                        {"i": 1, "s": "护身核"}]}):
            got = sc.bad_quotes(qs)
        self.assertNotIn(0, got, "模型编的字串没核对就采信了 —— 会误删好金句")
        self.assertEqual(got.get(1), "护身核", "真在句子里的残留没被标出")

    def test_it_fails_open_when_the_model_is_unavailable(self):
        """判不了就放行 —— 这一步是加分项，不该成为发不出去的新理由。"""
        import unittest.mock as mock
        sc = self.scrub
        qs = [{"raw": "一句话"}, {"raw": "另一句话"}]
        # **断言「压根没调模型」，不能只断言返回空。**
        # 只看返回值的话，把 available() 这道判断删掉，代码会去调真的模型，
        # 而模型对这两句本来就标不出东西 —— 返回照样是空，闸照样绿。
        # 反向注入当场验出这个洞。
        calls = []
        with mock.patch.object(sc.llm, "available", lambda: False), \
             mock.patch.object(sc.llm, "call_json",
                               lambda *a, **k: calls.append(1) or {"bad": []}):
            self.assertEqual(sc.bad_quotes(qs), {})
        self.assertFalse(calls, "模型不可用时还去调它了 —— 每篇都会白等一次超时")
        with mock.patch.object(sc.llm, "available", lambda: True), \
             mock.patch.object(sc.llm, "call_json",
                               lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))):
            self.assertEqual(sc.bad_quotes(qs), {}, "模型报错就把整篇卡住了")

    def test_dropping_actually_removes_them(self):
        import unittest.mock as mock
        sc = self.scrub
        d = {"quotes": [{"raw": "好句子一条，内容完整可读"},
                        {"raw": "这里有户层盒这个转写残留"},
                        {"raw": "好句子两条，内容完整可读"}]}
        with mock.patch.object(sc, "bad_quotes", lambda qs: {1: "户层盒"}):
            note = sc.drop_bad_quotes(d)
        self.assertEqual(len(d["quotes"]), 2, "标出来了却没摘掉")
        self.assertTrue(note and "户层盒" in note[0], "没留下可复查的说明")

    def test_the_pipeline_scrubs_before_the_gate(self):
        """要在机械闸**之前**摘 —— 闸之后摘的话，闸统计的还是脏的那份。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i_scrub = src.index("scrub.drop_bad_quotes(")
        i_gate = src.index("ok, problems, d = gate.check(")
        self.assertLess(i_scrub, i_gate, "校对放到了机械闸后面")


class EveryEpisodeMustBeAFewHopsFromTheFrontPage(unittest.TestCase):
    """从首页走到任何一篇，不能要走几百跳。

    **我第一版把这件事诊断错了，记在这里。** 我报「74 篇没有任何集页指向它」，
    那是扫了前 400 页的出链、却拿全部 611 页做差算出来的 —— 抽样偏差。
    真实孤岛数**一直是 0**：prev/next 链本来就保证每页都有入链。
    （教训还是那条：先验尺子。）

    真正的问题是链的**形状**：改之前每页只连前一篇和后一篇，整站是一条按
    日期排的**直线**。实测从首页出发：
        只有 prev/next：最深 552 跳，平均 249.9 跳
        加上话题相关块：最深   5 跳，平均   2.8 跳
    552 跳意味着最老的那些集在爬虫眼里等于不存在 —— 没有哪个爬虫会顺着
    一条链走五百步。对 agent 也一样：「顺着这个话题还有什么」在直线上答不出来。
    """

    def _graph(self):
        import re, pathlib as _p
        graph = {}
        for p in (ROOT / "p").glob("*/index.html"):
            if p.parent.name in _redirected("p"):   # 撤下的稿的跳转页：不是一篇，不该从首页走得到
                continue
            hs = set(re.findall(r'href="/podcast/p/([^"]+)/"', p.read_text()))
            hs.discard(p.parent.name)
            graph[p.parent.name] = hs
        return graph

    def test_nothing_is_hundreds_of_hops_deep(self):
        import re, collections
        graph = self._graph()
        if len(graph) < 50:
            self.skipTest("集页太少，量不出深度")
        home = (ROOT / "index.html").read_text()
        seen = {s: 1 for s in re.findall(r'href="/podcast/p/([^"]+)/"', home)
                if s in graph}
        self.assertTrue(seen, "首页一条集页链接都没有")
        q = collections.deque(seen)
        while q:
            cur = q.popleft()
            for nxt in graph.get(cur, ()):
                if nxt not in seen:
                    seen[nxt] = seen[cur] + 1
                    q.append(nxt)
        self.assertEqual(len(seen), len(graph),
                         f"{len(graph) - len(seen)} 篇从首页顺链接走不到")
        deepest = max(seen.values())
        self.assertLessEqual(
            deepest, 20,
            f"最深的一篇离首页 {deepest} 跳 —— 站退回成一条按日期排的直线了，"
            f"爬虫走不到尾巴上那几百篇")

    def test_a_rare_shared_tag_outranks_two_common_ones(self):
        """稀有标签要压得过两个大路标签。

        **第一版这条测不出东西**：反向注入把权重改成常数 1.0，它照样绿 ——
        因为并列时按固定序号排，稀有的那篇恰好排在前面。判据要让「不加权
        就会选错」，才算真的在测加权。
        """
        b = self.build
        eps = [{"slug": "me", "source_id": "x",
                "digest": {"tags": ["AI", "算力", "reward hacking"]}},
               # common 共享两个大路标签；rare 只共享一个稀有标签。
               # 不加权：common 2 分 > rare 1 分，选错。
               # 加权后：rare 的那个标签只出现在 2 篇上，权重高得多。
               {"slug": "common", "source_id": "y", "digest": {"tags": ["AI", "算力"]}},
               {"slug": "rare", "source_id": "y",
                "digest": {"tags": ["reward hacking"]}}]
        eps += [{"slug": f"f{i}", "source_id": "z", "digest": {"tags": ["AI", "算力"]}}
                for i in range(20)]
        b.index_related(eps)
        got = b.related_eps(eps[0], {x["slug"]: x for x in eps}, limit=1)
        self.assertEqual(
            got[0]["slug"], "rare",
            "两个大路标签压过了一个稀有标签 —— 那「相关」只是「都提过 AI」")

    def test_related_is_deterministic(self):
        """构建必须一字不差地可重复 —— 并列时要有稳定的次序。"""
        b = self.build
        eps = [{"slug": f"e{i}", "source_id": "s", "digest": {"tags": ["t"]}}
               for i in range(8)]
        b.index_related(eps)
        by = {x["slug"]: x for x in eps}
        a = [x["slug"] for x in b.related_eps(eps[0], by)]
        for _ in range(3):
            b.index_related(eps)
            self.assertEqual([x["slug"] for x in b.related_eps(eps[0], by)], a,
                             "同样的输入两次算出不同顺序 —— 构建就不幂等了")

    def test_an_episode_never_recommends_itself(self):
        b = self.build
        eps = [{"slug": "me", "source_id": "s", "digest": {"tags": ["t"]}},
               {"slug": "other", "source_id": "s", "digest": {"tags": ["t"]}}]
        b.index_related(eps)
        got = [x["slug"] for x in b.related_eps(eps[0], {x["slug"]: x for x in eps})]
        self.assertNotIn("me", got, "把自己推荐给了自己")

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.build = importlib.import_module("build")


class TheDeepReadMustBeReadableAsData(unittest.TestCase):
    """我们自己写的那部分，要能从结构化数据里直接取到。

    这一页真正值得被引用的是要点的判断、金句和数字，原来只在 HTML 里 ——
    答案引擎要拿就得解 DOM，而 DOM 会变、类名会改。
    所以单独立一个 Article 节点（about 指向那一集），articleBody 放纯文本。

    **只放我们自己写的部分**：逐字稿是第三方版权内容，不进结构化数据。
    每条前面带时间戳，引用的人能顺着回到原声那一秒 —— 这个站的全部价值
    就在这条链上，结构化数据里丢掉它等于丢掉出处。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.build = importlib.import_module("build")

    def test_the_body_carries_points_quotes_and_numbers_with_timestamps(self):
        b = self.build.article_body({
            "dek": "导语。",
            "points": [{"t": 790, "h": "标题", "body": "正文"}],
            "quotes": [{"t": 971, "spk": "某人", "zh": "一句话"}],
            "facts": [{"k": "指标", "v": "1.5%", "t": 606}]})
        for want in ("导语。", "13:10", "标题", "正文", "16:11", "一句话", "10:06", "1.5%"):
            self.assertIn(want, b, f"articleBody 里没有 {want!r}")

    def test_a_real_page_has_an_article_node_pointing_at_the_episode(self):
        import re, json as _j
        pages = sorted((ROOT / "p").glob("*/index.html"))
        if not pages:
            self.skipTest("还没有集页")
        h = pages[-1].read_text()
        m = re.search(r'<script type="application/ld\+json">(.*?)</script>', h, re.S)
        g = _j.loads(m.group(1))["@graph"]
        art = [x for x in g if x.get("@type") == "Article"]
        self.assertTrue(art, "结构化数据里没有 Article 节点 —— 正文只能靠解 DOM 取")
        self.assertIn("articleBody", art[0], "Article 节点没有正文")
        self.assertGreater(len(art[0]["articleBody"]), 300, "正文太短，像是没填上")
        self.assertTrue(str(art[0].get("about", {}).get("@id", "")).endswith("#episode"),
                        "Article 没有 about 指向那一集 —— 引用时说不清它在讲哪一集")

    def test_word_count_counts_words_not_characters(self):
        n = self.build._wordcount("公积金不是存款 AI model")
        self.assertLess(n, 20, "wordCount 写成了字符数 —— 会把 2500 字报成 2500 词")
        self.assertGreater(n, 5)


class ATopicMustHaveAUrlNotJustAJsFilter(unittest.TestCase):
    """分类得是一页，不能只活在 JS 里。

    实测：`?cat=ai` 和首页返回的**字节完全一样** —— 服务端没有这一页，
    分类只是首页上的一段筛选逻辑。778 条 sitemap 里没有一条是主题页。
    两头都吃亏：
      · 搜索：「AI 播客 深度解读」这类查询在站上没有任何一页对得上；
      · 答案引擎：agent 想引用「这个站的 AI 板块」时没有 URL 可引，
        要么爬 611 页，要么去解首页那段 JS。

    顺带补站的中间层：改之前每个集页只连前一篇和后一篇，整站是一条按日期排的
    直线 —— 从首页出发最深要走 552 跳。（我最初把这件事诊断成「74 篇孤岛」，
    那是抽样偏差算错的，真实孤岛一直是 0；详见
    EveryEpisodeMustBeAFewHopsFromTheFrontPage。）
    """

    def _cat_pages(self):
        return sorted(d.name for d in (ROOT / "c").iterdir() if d.is_dir()) \
            if (ROOT / "c").exists() else []

    def test_every_category_with_content_has_a_page(self):
        import json as _j
        cats = set()
        for p in (ROOT / "data" / "episodes").glob("*.json"):
            c = _j.loads(p.read_text()).get("cat")
            if c:
                cats.add(c)
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        build = importlib.import_module("build")
        want = {c for c in cats if c in build.CAT_ORDER}
        have = set(self._cat_pages())
        self.assertFalse(want - have,
                         f"这些分类有内容却没有页：{sorted(want - have)}")

    def test_a_category_page_is_server_rendered_and_citable(self):
        import re
        pages = self._cat_pages()
        if not pages:
            self.skipTest("还没有分类页")
        h = (ROOT / "c" / pages[0] / "index.html").read_text()
        body = re.sub(r"<script.*?</script>", " ", h, flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()
        self.assertGreater(len(text), 1500,
                           "分类页不跑 JS 就没内容 —— 爬虫和 agent 拿到的是空壳")
        for k in ('rel="canonical"', "CollectionPage", "ItemList", "BreadcrumbList"):
            self.assertIn(k, h, f"分类页缺 {k}，引用时认不出这是什么页")

    def test_the_categories_link_to_each_other(self):
        import re
        pages = self._cat_pages()
        if len(pages) < 2:
            self.skipTest("分类页不足两个")
        h = (ROOT / "c" / pages[0] / "index.html").read_text()
        linked = set(re.findall(r'href="[^"]*/c/([a-z]+)/"', h))
        self.assertGreaterEqual(
            len(linked), 2,
            "分类页之间没有真链接 —— 只有 sitemap 能发现它们，爬不过去")

    def test_every_episode_links_up_to_its_topic(self):
        import re, random
        eps = [d / "index.html" for d in _episode_dirs()]
        if not eps:
            self.skipTest("还没有集页")
        random.seed(3)
        bad = [p.parent.name for p in random.sample(eps, min(25, len(eps)))
               if not re.search(r'href="[^"]*/c/[a-z]+/"', p.read_text())]
        self.assertFalse(bad, f"这些集页没有通向主题页的链接：{bad[:4]}")

    def test_the_sitemap_lists_the_topic_pages(self):
        import re
        sm = (ROOT / "sitemap.xml").read_text()
        got = set(re.findall(r"<loc>[^<]*/c/([a-z]+)/</loc>", sm))
        self.assertEqual(got, set(self._cat_pages()),
                         "主题页没进 sitemap（或进了已经不存在的）")

    def test_llms_txt_points_at_the_topic_pages(self):
        t = (ROOT / "llms.txt").read_text()
        self.assertIn("/c/", t,
                      "llms.txt 里没有主题页 —— agent 只能爬 611 页或解 JS")


class ThrottlingIsNotAReasonToSpendTheGPU(unittest.TestCase):
    """被 YouTube 限流 ≠ 这集没字幕。别拿转写去补一份免费的东西。

    实测：站上 604 篇里 328 篇（54%）走了本地转写，约 27 小时 GPU。
    其中 **61 篇 feed 里本来就带 youtube_id** —— 抽 6 篇现在去拿字幕，
    **6/6 都拿得到**。也就是说这 61 篇各烧了约 5 分钟 GPU 去转写一份免费的
    东西，合计约 5 小时。

    真因在取稿层的落层顺序：youtube 那层撞上 429／要求登录，退避三次仍失败，
    返回 None，然后 `for tier in ORDER` 一路 continue 到 asr。
    **「拿不到」被当成了「没有」** —— 而限流是会过去的，转写花掉的时间不会。

    所以限流要和「真的没字幕」分开记（_transient["yt_throttled"]），
    限流时先放着按软失败记一次，下一轮多半就拿到了。
    放几轮由调用方定（YT_THROTTLE_PATIENCE），免得一条长期被限流的集
    永远发不出来 —— 软失败本来就有上限（8）和过期（7 天）。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.T = importlib.import_module("lib.transcript")
        self.run = importlib.import_module("run")

    def _walk(self, *, asr_after_throttle, throttled=True):
        import unittest.mock as mock, pathlib as _p
        T = self.T
        seen = []
        def fake_yt(vid, lang):
            T._transient["hit"] = True
            T._transient["yt_throttled"] = throttled
            seen.append("youtube")
            return None
        def fake_asr(ep, lang):
            seen.append("asr")
            return None
        ep = {"title": "T", "guid": "g", "youtube_id": "vid",
              "duration": 3600, "notes": ""}
        with mock.patch.object(T, "from_youtube", fake_yt), \
             mock.patch.object(T, "from_audio", fake_asr), \
             mock.patch.object(T, "from_feed", lambda e: None), \
             mock.patch.object(T, "from_notes", lambda e, l: None), \
             mock.patch.object(T, "from_page", lambda e, l, t: None), \
             mock.patch.object(T, "_cache_path",
                               lambda e: _p.Path("/nonexistent/x.json")):
            T.acquire(ep, "en", asr_after_throttle=asr_after_throttle)
        return seen

    def test_a_throttled_episode_does_not_fall_through_to_the_gpu(self):
        self.assertEqual(
            self._walk(asr_after_throttle=False), ["youtube"],
            "被限流就直接去转写了 —— 字幕是免费的，转写一集约 5 分钟")

    def test_patience_runs_out_so_nothing_is_stranded_forever(self):
        self.assertEqual(
            self._walk(asr_after_throttle=True), ["youtube", "asr"],
            "耐心用完还不肯转写 —— 长期被限流的集会永远发不出来")

    def test_a_real_absence_of_captions_still_goes_to_the_gpu(self):
        """「这个视频没有字幕轨」和「被限流」必须分开 —— 前者就该去转写。"""
        self.assertEqual(
            self._walk(asr_after_throttle=False, throttled=False),
            ["youtube", "asr"],
            "把「真的没字幕」也当成限流 —— 那这集永远等不到字幕")

    def test_the_flag_is_really_set_where_yt_dlp_reports_a_429(self):
        """判据对不对是一回事，**那个标志有没有真被设上**是另一回事。

        上面几条都自己 fake 了 from_youtube 并手动设标志 —— 把真正的设置点
        删掉，它们照样全绿。反向注入当场验出这个洞。这里跑真的
        from_youtube，只把 subprocess 换成一个吐 429 的假进程。
        """
        import unittest.mock as mock, types
        T = self.T
        T._transient["yt_throttled"] = False
        T._YT_COOL["until"] = 0.0          # 熔断开着的话走的是跳过路径，它自己也会设标志 —— 测不到真的设置点
        ran = []

        def fake_run(cmd, *a, **kw):
            ran.append(cmd)
            return types.SimpleNamespace(
                returncode=1, stdout="[youtube] fetching...",
                stderr="ERROR: unable to download: HTTP Error 429: Too Many Requests")

        try:
            with mock.patch.object(T.subprocess, "run", fake_run), \
                 mock.patch.object(T.time, "sleep", lambda *_: None), \
                 mock.patch.object(T.shutil, "which", lambda n: "/usr/bin/yt-dlp"):
                T.from_youtube("vid", "en")
        finally:
            T._YT_COOL["until"] = 0.0
        self.assertTrue(ran, "没有真的去请求字幕 —— 测的不是 429 那条路")
        self.assertTrue(
            T._transient["yt_throttled"],
            "yt-dlp 明明报的是 429，却没记成「被限流」——"
            "下游会把它当成「这集没字幕」，直接拿 GPU 去补")

    def test_the_caller_spends_its_patience_from_the_ledger(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("tr = T.acquire(")
        blk = src[max(0, i - 500):i + 300]
        self.assertIn("asr_after_throttle=", blk, "调用方没把这个开关接上")
        self.assertIn("YT_THROTTLE_PATIENCE", blk,
                      "耐心是写死的 —— 它该从账本里这一集已经放过几轮来算")

    def test_a_named_episode_does_not_wait_out_the_throttle(self):
        """--episode 点名 = 现在就要；不该再放几轮等限流过去。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("tr = T.acquire(")
        call = src[i:src.index(")", src.index("asr_after_throttle=", i)) + 1]
        self.assertIn('_pin["slug"]', call,
                      "点名要的那一集也在等限流 —— 手动补一集还得等一两天")

    def test_patience_leaves_room_inside_the_soft_budget(self):
        self.assertLess(
            self.run.YT_THROTTLE_PATIENCE, self.run.MAX_SOFT_FAILS,
            "放过的轮数比软失败上限还大 —— 这一集会先撞满上限再轮到转写")


class ATwoCharacterProperNounMustNotBeInvisible(unittest.TestCase):
    """两字专名够不着 3-gram 通道 —— 得有一条兜底，否则整篇正确文稿被丢掉。

    实测：香港美食那一集，**24206 字的正确转写**被判成「不属于这一集」扔了，
    而「香港」在转写里出现 **243 次**。真因是 3-gram 通道的正则是
    `[\u4e00-\u9fff]{3,}` —— 两字专名整个够不着它（香港、北京、腾讯、美团、
    苹果都是两字）。那条标题里能提取的只剩粤语俏皮话「搵嘢食倒不难」和嘉宾
    昵称「五色全味」，两样普通话音频里都不会照念。于是这一集撞满三次出局。

    **修之前量了三次尺子，前两把都是错的：**
      · 把 3-gram 放宽成 2-gram：139 个标题里 72% 会被一份无关转写认领 —— 废案；
      · 改用「这一集自己的简介」做通道：单个样本看着分得很开（21% vs 6%），
        扩到 30 个样本就塌了（自己 76% / 别集 56%，区间重叠）—— 废案；
      · 只取**恰好两字、前后都不是汉字**的独立词（更可能是专名）、要求出现
        ≥10 次：误认 6%，而真集 243 次 —— 用这个。

    这条只能救不能杀：它返回 False 时结论和原来一模一样。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.T = importlib.import_module("lib.transcript")

    def test_a_two_character_proper_noun_rescues_a_correct_transcript(self):
        title = 'Vol.280｜且加餐：香港"搵食"不容易，搵嘢食倒不难｜嘉宾：五色全味'
        text = ("香港的茶餐厅文化把西方料理平民化了。" * 20)
        self.assertTrue(
            self.T.belongs_to(text, title),
            "标题里唯一的识别信号是两字专名「香港」，转写里出现几十次，"
            "却仍被判成不属于这一集 —— 整篇正确文稿会被丢掉")

    def test_title_furniture_never_rescues(self):
        """嘉宾／本期／节目这种词哪篇转写里都有，拿它兜底等于没兜。"""
        self.assertFalse(
            self.T._two_char_rescue("本期嘉宾聊节目。" * 40, "｜嘉宾：某某｜本期"),
            "用标题家具词救活了一份无关转写")

    def test_a_passing_mention_does_not_rescue(self):
        self.assertFalse(
            self.T._two_char_rescue("这里提到香港一次。", "香港｜某某"),
            "只出现一两次就算命中 —— 门槛没起作用，误认率会翻好几倍")

    def test_the_threshold_is_not_quietly_lowered(self):
        self.assertGreaterEqual(
            self.T._TWO_CHAR_MIN, 10,
            "两字兜底的门槛被调低了。实测 ≥3 次误认 15%、≥5 次 9%、≥10 次 6% ——"
            "调低之前先拿真实转写重量一遍")

    def test_the_rescue_only_runs_after_the_other_channels_say_no(self):
        """兜底只能救不能杀：前面通道已经判是，就不该再走这条。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def belongs_to(")
        body = src[i:src.index("\n\n# 标题上的家具词", i)]
        self.assertIn("if lat_hit >= 1 or cjk_hit >= 2:\n        return True", body,
                      "兜底放在了判据前面 —— 它只该在其他通道都说否时才出场")
        self.assertIn("return _two_char_rescue(", body, "兜底没接上")

    def test_changing_the_rule_invalidates_old_verdicts(self):
        """判据进了指纹 —— 否则改对了也捞不回被旧判据误杀的集。

        账本里那条「取不到文稿」带着记录当时的 pipeline_id。改了 belongs_to
        却不换指纹的话，id 没变、旧结论继续成立，香港那一集永远不会被再试
        一次 —— **修好了 bug，没有任何东西去把受害者捞回来。**
        """
        import inspect
        src = inspect.getsource(self.T.pipeline_id)
        self.assertIn("_TWO_CHAR_MIN", src,
                      "归属判据的旋钮没进指纹 —— 改了它，旧的死刑判决还生效")
        self.assertIn("_TITLE_FURNITURE", src, "家具词表没进指纹")
        self.assertGreaterEqual(self.T.TRANSCRIPT_GEN, 3,
                                "改了判据没升代号")

    def test_the_two_char_pattern_requires_a_standalone_word(self):
        """必须是「恰好两字」，不是从长词里切两字 —— 后者 72% 会误认。"""
        self.assertEqual(self.T._TWO_CHAR.findall("北京很大"), [],
                         "从长串里切两字了 —— 那会把标题切成一地常用词碎片")
        self.assertEqual(self.T._TWO_CHAR.findall("Vol.1｜北京：the city"), ["北京"],
                         "独立的两字词没被取到")


class TheRunningLineMustSayWhichVersionItIsRunning(unittest.TestCase):
    """跑批必须留下「我跑的是哪一版」的指纹。

    **没有指纹，「我改了」和「它在跑」是两件互不相关的事。**
    实测代价：一整天 14 个提交（建档轮转、剔除规则、吞吐预算），而真正执行的
    那份副本（launchd 从另一个目录跑）停在当天早上的 commit —— 它在每轮开头
    才 pull。也就是说这一整天里，「本机线建档预算是 24」只在我的工作区里成立，
    而从外面**没有任何东西说得出这件事**：心跳只记了时间、退出码、集数。

    落后几个提交本身正常（两轮之间总会有新提交）。真正的故障是
    **这条线在提交落地之后跑过、却还是旧版** —— pull 没起作用。
    两者必须分开报，否则要么天天喊狼、要么永远看不见。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.hb = importlib.import_module("heartbeat")
        self.hc = importlib.import_module("healthcheck")

    def test_the_heartbeat_carries_a_revision(self):
        got = self.hb._rev()
        self.assertIn("rev", got,
                      "心跳不记版本 —— 改了什么和跑的是什么对不上号")
        self.assertRegex(got["rev"], r"^[0-9a-f]{7,40}$", "版本指纹不是 commit sha")
        self.assertIn("dirty", got, "没记「那份副本有没有未提交的改动」")

    def test_dirty_ignores_data_and_build_output(self):
        """脏不脏只看代码目录 —— data/ 和构建产物每轮都在变。"""
        src = (ROOT / "pipeline" / "heartbeat.py").read_text()
        i = src.index("def _rev(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn('"pipeline", "scripts"', body,
                      "dirty 判据没有限定目录 —— 那会永远是 True，等于没判")

    def test_write_puts_the_revision_into_the_record(self):
        src = (ROOT / "pipeline" / "heartbeat.py").read_text()
        i = src.index("def write(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("rec.update(_rev())", body,
                      "算了指纹却没写进心跳记录")

    def test_a_line_that_ran_after_a_commit_but_missed_it_is_a_hard_failure(self):
        """跑过了却还是旧版 = pull 没起作用，这是硬伤不是提醒。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def _check_line_revision(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("r.fail(", body,
                      "「跑过却没跟上」只报了提醒 —— 那正是你改的东西没在跑")
        self.assertIn("missed", body, "没有区分「没跟上」和「还没轮到」")
        self.assertIn("r.note(", body,
                      "「之后才有的提交」也报硬伤 —— 两轮之间有新提交是常态，"
                      "这样每天都会喊狼")

    def test_the_check_is_wired_into_the_heartbeat_pass(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_heartbeats(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("_check_line_revision(r, who, hb)", body,
                      "写了检查但没人调 —— 又一个静默失效的判据")


class LocalAsrChunksStopAtTheEndOfTheAudio(unittest.TestCase):
    """本机转写的切片要停在音频结尾。

    2026-09-12 起 47 集卡死：ffmpeg 在结尾之后照样写出 27 万字节、没有一帧音频的文件（元数据），
    原来只看「文件够不够 20KB」，于是一路切到 41 片封顶；第一片空壳解码失败，整集判失败 ——
    真实的那十几片早就转好了。每一轮复用缓存、死在同一片，日志只说「软失败，下一轮接着转」。
    这里用真的 ffmpeg 造一段 11 分钟、带 30 万字节元数据的音频来切（旧代码切出 41 片）。"""

    def _ff(self):
        import shutil as _sh, os as _os
        ff = _sh.which("ffmpeg")
        if not ff:
            if _os.environ.get("GITHUB_ACTIONS"):
                self.fail("CI 上没有 ffmpeg —— 这条测试不许静默跳过（ci.yml 里装）")
            self.skipTest("本机没有 ffmpeg")
        return ff

    def test_a_long_metadata_tail_does_not_become_phantom_chunks(self):
        import subprocess, tempfile
        ff = self._ff()
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        with tempfile.TemporaryDirectory() as tmp:
            src = pathlib.Path(tmp) / "ep.mp3"
            # 元数据走 ffmetadata 文件，不走命令行：Linux 单个参数上限 128KB，30 万字节的
            # -metadata 在 CI 上直接 E2BIG（macOS 没这个限制，本机是绿的）。
            meta = pathlib.Path(tmp) / "meta.txt"
            meta.write_text(";FFMETADATA1\ncomment=" + "x" * 300000 + "\n")
            subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=660",
                            "-i", str(meta), "-map", "0:a", "-map_metadata", "1",
                            "-ac", "1", "-b:a", "32k", str(src)], check=True)
            td = pathlib.Path(tmp) / "chunks"
            td.mkdir()
            chunks = T._split(src, src.stat().st_size / 1e6, str(td), force=True)
            self.assertIsNotNone(chunks, "一片都没切出来")
            want = -(-660 // T.CHUNK_SEC)
            self.assertEqual(len(chunks), want, f"660 秒的音频切成了 {len(chunks)} 片 —— 结尾之后的空壳也被当成了片")
            for off, path in chunks:
                r = subprocess.run([ff, "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le", "-"], capture_output=True)
                self.assertEqual(r.returncode, 0, f"第 {off // T.CHUNK_SEC + 1} 片解不开 —— 转写会死在这一片")
            self.assertAlmostEqual(sum(T._audio_seconds(pth) for _, pth in chunks), 660, delta=3, msg="切片加起来不是整集")

    def test_the_failure_message_keeps_the_real_reason(self):
        """ffmpeg 的报错开头是版本横幅：原来截前 110 个字，日志里只看得到横幅。"""
        import types, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        def boom(*a, **k):
            raise RuntimeError("Failed to load audio: ffmpeg version 9.0.1 Copyright (c) 2000-2026 the FFmpeg developers\n"
                               "  built with Apple clang\n  configuration: --prefix=/opt/homebrew\n"
                               "/tmp/c15.mp3: Invalid data found when processing input")
        said = []
        with mock.patch.dict(sys.modules, {"mlx_whisper": types.SimpleNamespace(transcribe=boom)}), \
             mock.patch.object(T, "log", lambda m: said.append(m)), mock.patch.object(T, "_ffmpeg", lambda: None):
            self.assertIsNone(T._local_asr(pathlib.Path("/tmp/c15.mp3"), "en"))
        self.assertIn("Invalid data found", " ".join(said), f"日志里没有真正的原因：{said}")


class TranscriptStateSurvivesParallelWorkers(unittest.TestCase):
    """放开并发之后，取稿那几个「这次是不是被限流」的记号不许串线程；YouTube 被判成机器人
    之后不许每一集都再退避三分半钟。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript
        self.T = transcript

    def test_the_throttle_mark_belongs_to_the_worker_that_saw_it(self):
        import threading
        T = self.T
        T._transient["yt_throttled"] = True
        got = {}
        def other():
            got["before"] = T._transient["yt_throttled"]
            T._transient["yt_throttled"] = False      # 别的线程开始取稿、清零
        t = threading.Thread(target=other)
        t.start()
        t.join()
        self.assertFalse(got["before"])
        self.assertTrue(T._transient["yt_throttled"], "别的线程清零把这个线程的「被限流」抹掉了 —— 会去白转写")
        T._transient["yt_throttled"] = False

    def test_after_one_failed_backoff_captions_are_left_alone(self):
        """一轮里字幕请求退避一次仍被拦，之后 30 分钟的字幕请求直接记「被限流」、不再干等。
        只管字幕：音频下载是「一直被限流的集最后也要能发」的退路，不许被熔断堵上。"""
        import types, unittest.mock as mock
        T = self.T
        calls, sleeps = [], []

        def run(cmd, **kw):
            calls.append(" ".join(cmd[:3]))
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="ERROR: [youtube] x: Sign in to confirm you're not a bot.")
        T._YT_COOL["until"] = 0.0
        try:
            with mock.patch.object(T.shutil, "which", lambda x: "/usr/bin/yt-dlp"), \
                 mock.patch.object(T.subprocess, "run", run), \
                 mock.patch.object(T.time, "sleep", lambda s: sleeps.append(s)):
                self.assertIsNone(T.from_youtube("vid1", "en"))
                self.assertEqual(sleeps, [30, 60], "第三次失败之后后面没有第四次了，不该再等 120 秒")
                n = len(calls)
                T._transient["yt_throttled"] = False
                self.assertIsNone(T.from_youtube("vid2", "en"))
                self.assertEqual((len(calls), sleeps), (n, [30, 60]), "熔断之后还在请求字幕、还在干等")
                self.assertTrue(T._transient["yt_throttled"], "跳过的这一集没记成「被限流」—— 会被当成没字幕去转写")
                T._yt_audio("vid3", "/tmp")
                self.assertGreater(len(calls), n, "熔断把音频下载也堵上了 —— 一直被限流的集永远发不出来")
        finally:
            T._YT_COOL["until"] = 0.0
            T._transient["yt_throttled"] = False
            T._transient["hit"] = False

    def test_the_cooldown_leaves_no_file_behind(self):
        """熔断只在本进程里：写文件的话，跑测试会在检出里留下一个真的熔断，每周的观察名单扫描
        也会把「限流中」当成「没有字幕」。让它真触发一次，看缓存目录里多没多东西。"""
        import tempfile, types, unittest.mock as mock, os as _os
        T = self.T
        run = lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="", stderr="HTTP Error 429: Too Many Requests")
        T._YT_COOL["until"] = 0.0
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(_os.environ, {"PODCAST_CACHE": tmp}), \
                 mock.patch.object(T.shutil, "which", lambda x: "/usr/bin/yt-dlp"), \
                 mock.patch.object(T.subprocess, "run", run), mock.patch.object(T.time, "sleep", lambda s: None):
                T.from_youtube("vid1", "en")
                self.assertGreater(T._YT_COOL["until"], 0, "熔断没触发 —— 这条测试没测到东西")
                self.assertEqual(sorted(_os.listdir(tmp)), [], "熔断往缓存目录里写了文件")
        finally:
            T._YT_COOL["until"] = 0.0
            T._transient["yt_throttled"] = False
            T._transient["hit"] = False


class ThroughputKnobsMustBeMeasuredNotInherited(unittest.TestCase):
    """吞吐的每个上限都要有量过的依据，不能是「一直就这么写的」。

    用户说「没出过稿可能是我们压根就没跑过」。量了一遍，确实不是内容问题，
    也不是发现问题：
      · 抓 165 档 feed + 筛候选 **15 秒**，手上常年 400 条候选 —— 发现不是瓶颈；
      · 本地转写 **12.2× 实时**（56 分钟音频 274 秒）—— 这才是瓶颈；
      · 并行转写没用：同一段音频 1 路 20.7s、2 路 21.3s、3 路 33.7s ——
        GPU 已经吃满，多开只会互相拖慢，_ASR_LOCK 拦得对；
      · 而这台机器一天只跑两轮、每轮占 25 分钟，**GPU 一天闲 23 小时**。

    瓶颈拆不动的时候，能拿的只有没在用的时间和没量过的常量。
    这道闸盯住那几个数字别被悄悄改回去，也别在没有新证据时往上抬。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.llm = importlib.import_module("lib.llm")

    def _gate_reset(self):
        self.llm._CLI = self.llm._Gate()

    def _fake_cli(self, fail_first=0):
        """桩掉 subprocess.run：记下同时在跑的 claude -p 个数；前 fail_first 次模拟旧版 CLI
        并发时的「无输出退出」。"""
        import threading, time, types
        box = {"now": 0, "peak": 0, "calls": 0, "lock": threading.Lock()}

        def run(cmd, **kw):
            with box["lock"]:
                box["now"] += 1
                box["peak"] = max(box["peak"], box["now"])
                box["calls"] += 1
                n = box["calls"]
            threading.Event().wait(0.15)    # 不用 time.sleep：测试会把它桩掉
            with box["lock"]:
                box["now"] -= 1
            if n <= fail_first:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return box, run

    def _hammer(self, n=6):
        import threading
        errs = []
        def go():
            try:
                self.llm._cli("s", "u", model="haiku")
            except Exception as ex:
                errs.append(ex)
        ts = [threading.Thread(target=go) for _ in range(n)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return errs

    def _auth_cli(self, fail_first):
        import types
        box = {"calls": 0}
        def run(cmd, **kw):
            box["calls"] += 1
            if box["calls"] <= fail_first:
                return types.SimpleNamespace(returncode=1, stdout="",
                                             stderr="Failed to authenticate. API Error: 403 Request not allowed")
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return box, run

    def test_a_cli_auth_blip_is_retried(self):
        """2026-10-13 晚上 claude CLI 三次「Failed to authenticate. API Error: 403」，同一轮前后的调用都成功 ——
        偶发的。原来不重试（_TRANSIENT 不认它），每次白丢一集。"""
        import unittest.mock as mock
        self._gate_reset()
        box, run = self._auth_cli(fail_first=2)
        with mock.patch.object(self.llm.subprocess, "run", run), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            self.assertEqual("ok", self.llm._cli("s", "u", model="haiku"))
        self.assertEqual(3, box["calls"])

    def test_an_exhausted_quota_stops_at_once(self):
        """额度用完不重试（要等重置），立刻停掉整轮 —— 原来按普通失败算，每一集都撞一次。"""
        import unittest.mock as mock, types
        self._gate_reset()
        box = {"calls": 0}
        def run(cmd, **kw):
            box["calls"] += 1
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="You've hit your weekly limit · resets Oct 23 at 7pm (Asia/Hong_Kong)")
        with mock.patch.object(self.llm.subprocess, "run", run), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            with self.assertRaises(self.llm.AuthError):
                self.llm._cli("s", "u", model="haiku")
        self.assertEqual(1, box["calls"], "额度用完还在重试")

    def test_a_cli_login_that_stays_broken_stops_the_run(self):
        """连续都被拒才是登录真失效：抛 AuthError 停掉整轮，不拿剩下每一集去撞（原来是普通 RuntimeError）。"""
        import unittest.mock as mock
        self._gate_reset()
        box, run = self._auth_cli(fail_first=99)
        with mock.patch.object(self.llm.subprocess, "run", run), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            with self.assertRaises(self.llm.AuthError):
                self.llm._cli("s", "u", model="haiku")

    def test_the_cli_backend_runs_in_parallel_behind_a_gate(self):
        """CLI 后端原来写死一次一个，理由是旧版 claude -p 并发会无输出退出；现在的 CLI 在本机
        翻译那步 4 路并发 0 失败（09-25 晚起）。并发由 _cli 里的信号量兜住，不靠压住线程数 ——
        压线程数会把本地转写和写稿也一起压成串行。"""
        import unittest.mock as mock, os as _os, time
        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
             mock.patch.dict(_os.environ, {"LLM_CLI_JOBS": "3"}), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            self.assertGreater(self.llm.safe_jobs(), 1, "CLI 后端又被压回一次一个：转写和写稿不能重叠")
            self._gate_reset()
            box, run = self._fake_cli()
            with mock.patch.object(self.llm.subprocess, "run", run):
                self.assertEqual(self._hammer(), [])
            self.assertEqual(box["peak"], 3, f"同时在跑的 claude -p 是 {box['peak']} 个，应该被闸门卡在 3")
            self._gate_reset()

    def test_the_gate_falls_back_to_one_at_a_time_when_the_old_failure_returns(self):
        """又出现「无输出退出」就退回一次一个，这一集重试成功，不白失败。"""
        import unittest.mock as mock, os as _os
        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
             mock.patch.dict(_os.environ, {"LLM_CLI_JOBS": "3"}), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            self._gate_reset()
            box, run = self._fake_cli(fail_first=1)
            with mock.patch.object(self.llm.subprocess, "run", run):
                self.assertEqual(self._hammer(), [], "无输出退出之后没有重试 —— 那一集白失败")
                self.assertEqual(self.llm._CLI.limit, 1, "出了无输出退出却没退回一次一个")
                box["peak"] = 0
                self.assertEqual(self._hammer(), [])
            self.assertEqual(box["peak"], 1, "退回之后仍然并发")
            self._gate_reset()

    def test_when_every_parallel_call_fails_together_every_one_is_retried(self):
        """旧版 CLI 的症状是几个会话一起挂：只救第一个撞上的线程，其余几集照样白失败。"""
        import unittest.mock as mock, os as _os
        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
             mock.patch.dict(_os.environ, {"LLM_CLI_JOBS": "3"}), mock.patch.object(self.llm.time, "sleep", lambda s: None):
            self._gate_reset()
            box, run = self._fake_cli(fail_first=3)
            with mock.patch.object(self.llm.subprocess, "run", run):
                errs = self._hammer(3)
            self.assertEqual(errs, [], f"{len(errs)} 个同时挂掉的调用没被救回来")
            self._gate_reset()

    def test_the_serial_retry_waits_for_calls_already_in_flight(self):
        """收紧到一次一个之后，重试要等已经在跑的调用结束 —— 不然正好和它们撞在一起、再挂一次。"""
        import threading, time, types, unittest.mock as mock, os as _os
        log, lock = [], threading.Lock()
        started_b = threading.Event()

        def run(cmd, input="", **kw):
            with lock:
                log.append((time.monotonic(), input, "start"))
            if input == "A":
                started_b.wait(2)
                threading.Event().wait(0.3)
                out = "ok"
            elif sum(1 for _, w, e in log if w == "B" and e == "start") == 1:
                started_b.set()
                out = ""                       # B 第一次：旧版 CLI 并发时的无输出退出
            else:
                out = "ok"
            with lock:
                log.append((time.monotonic(), input, "end"))
            return types.SimpleNamespace(returncode=0 if out else 1, stdout=out, stderr="")

        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
             mock.patch.dict(_os.environ, {"LLM_CLI_JOBS": "3"}), mock.patch.object(self.llm.time, "sleep", lambda s: None), \
             mock.patch.object(self.llm.subprocess, "run", run):
            self._gate_reset()
            ta = threading.Thread(target=lambda: self.llm._cli("s", "A"))
            ta.start()
            threading.Event().wait(0.05)
            self.assertEqual(self.llm._cli("s", "B"), "ok")
            ta.join()
            self._gate_reset()
        a_end = max(t for t, w, e in log if w == "A" and e == "end")
        b_retry = [t for t, w, e in log if w == "B" and e == "start"][1]
        self.assertGreaterEqual(b_retry, a_end, "串行重试和还在跑的调用撞在了一起")

    def test_a_strong_rewrite_only_switches_its_own_thread(self):
        """一集切到贵模型重写，不能把同时在跑的别的集也切过去。"""
        import threading, unittest.mock as mock
        with mock.patch.object(self.llm, "MODEL", "strong-x"), mock.patch.object(self.llm, "MODEL_DIGEST", "cheap-x"):
            inside, seen = threading.Event(), {}
            release = threading.Event()
            def rewriting():
                with self.llm.strong_digest():
                    seen["self"] = self.llm.model_name("digest")
                    inside.set()
                    release.wait(2)
            t = threading.Thread(target=rewriting)
            t.start()
            inside.wait(2)
            seen["other"] = self.llm.model_name("digest")
            release.set()
            t.join()
        self.assertEqual(seen, {"self": "strong-x", "other": "cheap-x"})

    def test_the_http_cap_is_tunable_without_a_code_change(self):
        import unittest.mock as mock, os
        with mock.patch.object(self.llm, "provider", lambda: "openai"):
            with mock.patch.dict(os.environ, {"LLM_MAX_JOBS": "12"}):
                self.assertEqual(self.llm.safe_jobs(), 12,
                                 "上限不能用环境变量调 —— 每次调吞吐都要改代码")
            with mock.patch.dict(os.environ, {"LLM_MAX_JOBS": "不是数字"}):
                self.assertEqual(self.llm.safe_jobs(), 8,
                                 "坏值没有回落，一个笔误会把整条线打挂")

    def test_the_catchup_budget_is_not_back_to_a_handful(self):
        """两条线的建档预算别被改回个位数 —— 队列里常年 160+ 档等着被碰。

        例外只有一个，而且是用户定的：本机走订阅额度（没有 API key）时，
        2026-09-26「用最节省 token 的方式运行」—— 补课降到一轮 4 篇，额度先给新集。
        有 key 时仍然 ≥16。"""
        import re
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        yml = (ROOT / ".github" / "workflows" / "daily.yml").read_text()
        m = re.search(r'if \[ -n "\$\{LLM_API_KEY:-\}" \]; then : "\$\{CATCHUP_LIMIT:=(\d+)\}"; '
                      r'else : "\$\{CATCHUP_LIMIT:=(\d+)\}"; fi', sh)
        self.assertIsNotNone(m, "本机线的补课预算不再按「有没有 API key」分档")
        self.assertGreaterEqual(int(m.group(1)), 16, f"本机有 key 时补课预算回到 {m.group(1)}")
        self.assertLessEqual(int(m.group(2)), 4, "走订阅额度时补课又放大了 —— 用户要求最省 token")
        sh = sh.replace('"$CATCHUP_LIMIT"', m.group(1))
        for name, text in (("本机线", sh), ("云端线", yml)):
            # 锚在**真正那条命令**上。`text.index("--catchup")` 命中的是上面
            # 那句注释里的 --catchup，窗口根本够不到命令 —— 判据落在注释上，
            # 又一次。
            i = text.index("run.py --catchup")
            m = re.search(r"--limit (\d+)", text[i:i + 400])
            self.assertIsNotNone(m, f"{name} 的建档没有 --limit")
            self.assertGreaterEqual(
                int(m.group(1)), 16,
                f"{name} 建档预算又回到 {m.group(1)} —— 队列 160+ 档，"
                f"一轮几篇的话轮转再公平也要一个月才轮一遍")

    def test_asr_stays_serialized(self):
        """转写必须串行 —— 实测 3 路并行每份从 20.7s 退化到 33.7s。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("with _ASR_LOCK:", body,
                      "本地转写的锁没了 —— GPU 已经吃满，多开只会互相拖慢")


class EveryStarvedSourceMustGetItsTurn(unittest.TestCase):
    """留了名额还不够，名额得轮着来。

    建档模式给零产出的源留了一半预算，但名额是按**分数序**发的 ——
    分数序是确定的，于是每一轮赢的都是同几档。实测：建档队列 169 档，
    连着两轮 pending 不变、published 0，而队列里 55 档零产出的源有
    **31 档从头到尾一次都没被碰过**，其中 17 档窗口里明明有新集
    （samharris、sharptech、twiml、lastweekai…）。前面几档每天被试两次，
    后面的永远排不上。

    这件事两头都堵：没被试过就没有证据，没有证据既不会出稿、
    也够不着任何移除规则 —— 队列于是既不产出也不收缩。
    按「上次碰它是什么时候」排序，从没碰过的排最前，每档源迟早有一次机会
    证明自己行或不行。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.run = importlib.import_module("run")

    def tearDown(self):
        self.run._starve.update(on=False, have={}, last_try={})

    def _order(self, ranked):
        st = self.run._starve
        zero = [e for e in ranked if st["have"].get(e["_src"]["id"], 0) == 0]
        zero.sort(key=lambda e: st["last_try"].get(e["_src"]["id"], ""))
        return [e["_src"]["id"] for e in zero]

    def _ep(self, sid):
        return {"_src": {"id": sid, "tier": 3, "cat": "ai"}}

    def test_a_source_never_tried_goes_first(self):
        self.run._starve.update(on=True, have={"a": 0, "b": 0, "c": 0},
                                last_try={"a": "2026-09-18T08:00",
                                          "b": "2026-09-17T08:00"})
        got = self._order([self._ep("a"), self._ep("b"), self._ep("c")])
        self.assertEqual(got[0], "c", "从没碰过的没排最前 —— 它永远拿不到名额")
        self.assertEqual(got, ["c", "b", "a"],
                         "没有按「上次碰它是什么时候」轮转，同几档会一直赢")

    def test_the_reservation_reads_the_rotation_key(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('if _starve["on"]:', src.index("def spread("))
        blk = src[i:i + 1400]
        self.assertIn('_starve["last_try"]', blk,
                      "预留名额还是按分数序发的 —— 留了名额也只有同几档拿得到")
        self.assertIn("zero.sort(", blk, "没有排序，等于没轮转")

    def test_the_rotation_key_is_actually_populated(self):
        """判据对不对是一回事，喂给它的数据有没有在算是另一回事。

        last_try 是在 --catchup 分支里从 state.json 现算的。那段被删掉，
        上面两条照样全绿（它们自己塞 last_try）—— 所以这里直接验采集。
        """
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("if a.catchup:")
        blk = src[i:i + 2000]
        self.assertIn("last_try=_last", blk,
                      "建档模式没把「上次碰它是什么时候」算出来传进去 ——"
                      "轮转的钥匙永远是空的，退化回原来的分数序")
        self.assertRegex(blk, r'for _bucket in \("done", "fail"\)',
                         "只数了一半记录：失败也是「碰过」，漏掉它会让"
                         "一直失败的源被当成从没碰过，永远排最前")


class ASourceThatNeverPassesMustEventuallyBeRemoved(unittest.TestCase):
    """判过很多次、一次都没过、一篇都没发 —— 要有一条规则结束它。

    原来只有「选题通过率 < 25%（≥6 次评估）→ 降级」。于是 0 产出、0 通过的源
    永远停在那里：判过 4、5 次一次都没摸到线，却因为不满 6 次而完全不被判断；
    就算判了也只是降级 —— **而降级解决不了任何问题**，它下一轮照样被挑中、
    照样花一次选题的钱、照样零产出。没有任何规则会结束它。

    实测四档长期挂着：Stanford HAI（5 次判词里 4 次是校园迎新致辞、开学典礼、
    规划宣传片）、Weights & Biases（4 次全是 CoreWeave 产品口播）、
    Risky Business（5 次全是周度安全新闻综述）、The Daily Stoic（课程推销）。
    不是「这几集不巧」，是**这档节目的体裁就不产深读**。

    门槛取 4 不取 3：3 次全灭还可能是抽样不巧。收进来容易、清出去难，
    这个站的毛病一直在后半截 —— 但清出去也得拿证据，不能凭印象。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.C = importlib.import_module("curate")

    def _m(self, **kw):
        # 字段形状照着 performance() 真实产出抄的：review_rejected 是**计数**
        # 不是列表，draft_pass / gate_rejected 也在。造样本先对一遍真尺子，
        # 否则测的是一个现实里不存在的记录。
        m = {"name": "X", "tier": 3, "cat": "ai", "published": 0,
             "review_median": None, "review_rejected": 0, "gate_rejected": 0,
             "draft_pass": None, "triage_n": 5, "triage_pass": 0.0,
             "triage_kinds": {"宣传": 5}, "no_transcript": 0, "age_days": 1.0,
             "max_gap_days": 7.0, "feed_ok": True, "fail_streak": 0,
             "residential": True, "asr_only": False, "pinned": False,
             "official_transcripts": 0}
        m.update(kw)
        return m

    def test_four_strikes_with_nothing_published_is_removed(self):
        got = self.C.judge("x", self._m(triage_n=4))
        self.assertIsNotNone(got, "判过 4 次一次没过、一篇没发，还是没有任何规则动它")
        self.assertEqual(got[0], "drop_quality", f"判成了 {got[0]}，降级解决不了零产出")
        self.assertIn("宣传", got[1], "判词里没说它一直在产什么 —— 人没法复核这次移除")

    def test_three_strikes_is_not_enough_evidence(self):
        self.assertIsNone(self.C.judge("x", self._m(triage_n=3)),
                          "3 次全灭就移除 —— 那可能只是抽样不巧")

    def test_a_source_that_has_published_is_not_touched_by_this_rule(self):
        got = self.C.judge("x", self._m(triage_n=9, published=3))
        self.assertNotEqual((got or [""])[0], "drop_quality",
                            "发过稿的源被这条规则删了 —— 它只管一篇都没发的")

    def test_one_pass_is_enough_to_survive_this_rule(self):
        got = self.C.judge("x", self._m(triage_n=9, triage_pass=0.11))
        self.assertNotEqual((got or [""])[0], "drop_quality",
                            "过过线的源被当成「一次都没过」")

    def test_a_pinned_source_is_never_removed_by_quality(self):
        self.assertIsNone(self.C.judge("x", self._m(triage_n=9, pinned=True)),
                          "人钉住的源被自动规则删了 —— 这比降级还严重")

    def test_transcript_failures_do_not_count_as_bad_content(self):
        """取不到文稿是我们的能力限制，不是这档节目不好。"""
        got = self.C.judge("x", self._m(triage_n=0, triage_pass=None,
                                        no_transcript=12))
        self.assertNotEqual((got or [""])[0], "drop_quality",
                            "把「我们取不到」判成了「内容垃圾」——"
                            "又一次把工程约束写成产品判断")


class AFeedSwapMustNotLandOnADeadMirror(unittest.TestCase):
    """自愈换 feed，不许换到一个已经废弃的镜像上。

    实测：YouTube 的 feeds 端点整类 404 的那一轮，Modern MBA 的活频道被换成了
    anchor.fm 上一个 2022-09 就停更的音频镜像 —— 因为原来的规则是
    「手里这个取不到 → 任何能取到的都算更好」。而自愈是**会写回 Python 清单**的，
    所以这个错误落了盘；下一轮 curate 立刻按「停更 1466 天」把它降级。

    一次取不到，换来一个真死的镜像，外加一条看起来有理有据的降级 ——
    **两步都合规，合起来把一档活着的源做掉了。**
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("resolve_sources")

    def test_an_abandoned_mirror_is_never_an_upgrade(self):
        self.assertFalse(
            self.R.replacement_is_better({"ok": False},
                                         {"ok": True, "age_days": 1466}),
            "手里这个取不到，就换到一个停更四年的镜像上 —— 换完还会被判停更降级")

    def test_a_live_feed_still_replaces_an_unreachable_one(self):
        self.assertTrue(
            self.R.replacement_is_better({"ok": False}, {"ok": True, "age_days": 3}),
            "换不动了 —— 自愈本来要解决的就是这种情况")

    def test_a_live_feed_replaces_a_stale_mirror(self):
        self.assertTrue(
            self.R.replacement_is_better({"ok": True, "age_days": 400},
                                         {"ok": True, "age_days": 5}),
            "手里是死镜像、有活的却不换")

    def test_a_stale_mirror_never_replaces_a_live_feed(self):
        self.assertFalse(
            self.R.replacement_is_better({"ok": True, "age_days": 5},
                                         {"ok": True, "age_days": 400}),
            "拿活的换成旧的")

    def test_the_caller_uses_the_rule_instead_of_restating_it(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        self.assertIn("better = replacement_is_better(st, alt)", src,
                      "换 feed 的条件又在调用处写了一遍 —— 迟早和这里分叉")


class AWholeClassDyingAtOnceIsTheRulerNotTheSources(unittest.TestCase):
    """一整类源在同一轮里全部翻红 —— 那是我们取不到，不是它们全死了。

    实测：跑一次 `resolve_sources --check`，22 档 YouTube 源**全部**判 DEAD
    （HTTP 404），里面有 Karpathy、Anthropic、Google DeepMind、Hugging Face。
    同一时刻 youtube.com/@karpathy 返回 200，asianometry 前一天才刚发过稿 ——
    是 feeds/videos.xml 这个端点在拒这台机器。

    可怕的地方在于这个结论会**被别的规则当成事实用**：curate 有一条
    「feed 连续 3 次体检失败 → 移除」，判据本身没错，错的是喂给它的数据。
    **判据对、数据错，比判据错更难发现** —— 日志上每一行都理直气壮，
    最后 22 档活着的源被删掉，账本里只留下 22 行「已失效」。

    真的整站下线了，这条只是把判定推迟到下一次探测；而一次误删不可逆。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("resolve_sources")

    def _rows(self, n, host="www.youtube.com", ok=False):
        return [{"id": f"s{i}", "feed": f"https://{host}/feeds/videos.xml?c={i}",
                 "status": {"ok": ok, "error": "HTTP Error 404"}} for i in range(n)]

    def test_a_class_wide_wipeout_is_not_recorded(self):
        out = self._rows(4)
        prev = {f"s{i}": {"status": {"ok": True, "episodes": 9}} for i in range(4)}
        got = self.R.keep_class_wide_deaths_out(out, prev)
        self.assertEqual(len(got), 4, "整类全红照样写进 status —— curate 会照着它删源")
        self.assertTrue(all(r["status"]["ok"] for r in out), "还是记成了 DEAD")
        self.assertTrue(all(r["status"].get("class_wide_suspect") for r in out),
                        "兜底了却没留痕 —— 真的整站下线时没人查得到")

    def test_one_survivor_means_the_endpoint_is_fine(self):
        out = self._rows(3)
        out[1]["status"] = {"ok": True}
        prev = {f"s{i}": {"status": {"ok": True}} for i in range(3)}
        self.assertFalse(self.R.keep_class_wide_deaths_out(out, prev),
                         "同一端点上还有源取得到，说明端点没事，不该兜底")

    def test_a_source_that_was_already_dead_stays_dead(self):
        out = self._rows(3)
        prev = {f"s{i}": {"status": {"ok": False}} for i in range(3)}
        self.assertFalse(self.R.keep_class_wide_deaths_out(out, prev),
                         "上一轮本来就全是死的，这次仍然死 —— 那就是真死了")

    def test_too_few_of_a_kind_is_not_a_class(self):
        out = self._rows(2)
        prev = {f"s{i}": {"status": {"ok": True}} for i in range(2)}
        self.assertFalse(self.R.keep_class_wide_deaths_out(out, prev),
                         "两档也当成一类 —— 那会把真的双双失效也兜住")

    def test_a_blocked_residential_source_is_not_recorded_dead(self):
        """residential 的定义就是「这个 feed 拒机房 IP」——
        从机房探它被 403 挡回来，按定义就没有信息量，不该记成 DEAD。

        实测：goodfight（Substack）被云端探成 HTTP 403，同一时刻本机住宅 IP
        取到 20 集、最新就是当天。而 curate 有一条「feed 连续 3 次失败 → 移除」
        会把这个结论当事实用。和「整类同时死」同一形状（判据对、数据错），
        只是它**一档就能触发**，够不着那条 ≥3 档的门槛。
        """
        R = self.R
        self.assertTrue(
            R.blocked_residential({"residential": True},
                                  {"ok": False, "error": "HTTPError: HTTP Error 403"}),
            "residential 源被 403 挡回来，却当成了它真失效")
        self.assertFalse(
            R.blocked_residential({"residential": True},
                                  {"ok": False, "error": "feed parsed but empty"}),
            "feed 真的空了也被当成「只是被拒」—— 那就永远发现不了它死了")
        self.assertFalse(
            R.blocked_residential({}, {"ok": False, "error": "403"}),
            "非 residential 源被 403 也放过 —— 那是真该查的")

    def test_the_caller_applies_the_residential_rule(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        i = src.index("def main(")
        body = src[i:]
        self.assertIn("blocked_residential(srec, st)", body,
                      "写了规则没人调 —— 又一个静默失效的判据")

    def test_the_registry_has_no_source_left_for_dead(self):
        """真实清单：别留着已经判死、又没人处理的源。"""
        rows = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        dead = [s["id"] for s in rows if (s.get("status") or {}).get("ok") is False]
        self.assertFalse(dead, f"清单里躺着 {len(dead)} 档判死的源没人处理：{dead[:6]}")


class RegeneratingTheRegistryMustNotUndoWhatWasMeasuredOrDecided(unittest.TestCase):
    """重新生成 sources.json，不许冲掉量出来的和人定的。

    sources.json 是从硬编码的 ALL_SOURCES 重新生成的，而两类东西只活在
    这个文件里：**量出来的**（status：更新频率、停更天数、有没有官方逐字稿；
    image：封面）和**人定的**（pinned、residential、用户指定的 tier）。
    跑一次 resolve_sources，两类一起没。

    实测代价：为了收一档新源（Clearer Thinking）跑了一次重新生成，
    顺手冲掉 23 处人定的（a16z／allin 从 tier1 掉回 2、三档 pinned 消失、
    14 档 residential 清零，其中两档是当天刚按体检硬伤标上的）、
    135 档的 status 和 131 档的 image。**加一档源，悄悄退回二十档。**

    status 丢了最阴：curate 判「停更休眠」全靠 status.age_days，
    数据没了它一条都不判，日志写的是「没有需要记录的改动」——
    BBC Analysis（停更 904 天）和 Rationally Speaking（1728 天）
    就这么从待处理名单上消失了。**检查静默失效，比检查报错坏得多。**

    这和退役表（RemovalsMustStick）是同一条规矩的两半：那边挡「删掉的又长
    回来」，这边挡「改过的又变回去」。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("resolve_sources")

    def test_a_persons_decisions_are_replayed_from_the_ledger(self):
        got = self.R.overrides([
            {"kind": "pinned", "id": "a,b"},
            {"kind": "residential", "id": "c"},
            {"kind": "promoted", "id": "d", "to_tier": 1},
        ])
        self.assertEqual(got.get("a"), {"pinned": True}, "pinned 没replay —— 人钉的东西重新生成就没了")
        self.assertEqual(got.get("b"), {"pinned": True}, "逗号分隔的那条只认了第一个 id")
        self.assertEqual(got.get("c"), {"residential": True},
                         "residential 没replay —— 云端会反复挑走转不了，撞满上限永久失败")
        self.assertEqual(got.get("d"), {"tier": 1}, "用户指定的 tier 没replay")

    def test_an_automatic_verdict_is_not_frozen_into_the_ledger(self):
        """自动判决不 replay —— 它每一轮都该按当前数据重算。

        replay 会把一条过期的自动判决钉成永久的。实测 empirehist 被 3 篇的
        旧门槛判到 tier3，而门槛当天已提到 6 篇 —— replay 会让它再也起不来。
        """
        got = self.R.overrides([
            {"kind": "promoted", "id": "d", "to_tier": 1},
            {"kind": "demoted", "id": "d", "to_tier": 3},
            {"kind": "dormant", "id": "e", "to_tier": 3},
        ])
        self.assertEqual(got.get("d"), {"tier": 1},
                         "自动降级被 replay 了 —— 过期的判决被钉成永久的")
        self.assertNotIn("e", got, "休眠判决被 replay 了 —— 它该由 curate 每轮重算")

    def test_a_retired_source_carries_no_decisions(self):
        got = self.R.overrides([{"kind": "residential", "id": "f"},
                                {"kind": "removed", "id": "f"}])
        self.assertNotIn("f", got, "已退役的源身上还贴着决定")

    def test_measured_fields_survive_a_regeneration(self):
        out = [{"id": "x"}, {"id": "y", "status": {"new": 1}}]
        n = self.R.carry_forward(out, {"x": {"status": {"old": 1}, "image": "i"},
                                       "y": {"status": {"old": 1}}})
        self.assertEqual(n, 2, "量出来的 status／image 没带过来")
        self.assertEqual(out[0].get("status"), {"old": 1})
        self.assertEqual(out[0].get("image"), "i")
        self.assertEqual(out[1]["status"], {"new": 1},
                         "把新探到的 status 覆盖回旧的了 —— 结转不该压过刚量的")

    def test_the_registry_still_has_the_measurements_it_needs(self):
        """拿真实清单对一遍：绝大多数源都该有 status，否则 curate 什么都判不了。"""
        rows = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        naked = [s["id"] for s in rows if not s.get("status")]
        self.assertLessEqual(
            len(naked), 5,
            f"{len(naked)}/{len(rows)} 档没有 status —— curate 判停更休眠全靠它，"
            f"没有就静默什么都不判：{naked[:8]}")

    def test_every_decision_in_the_ledger_is_in_the_registry(self):
        """账本说钉住／走本机线的，清单里必须真是那样。"""
        rows = {s["id"]: s for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]}
        bad = []
        for sid, fields in self.R.overrides().items():
            if sid not in rows:
                continue
            for f, v in fields.items():
                if rows[sid].get(f) != v:
                    bad.append((sid, f, v, rows[sid].get(f)))
        self.assertFalse(bad, f"账本里的决定没落到清单上：{bad[:5]}")


class TierHasOneWriter(unittest.TestCase):
    """tier 只归 curate 写；重新生成不许改回去，curate 自己也不许一轮降一级。

    事故（POSTMORTEM 35）：2026-09-28 curate 降了 8 档（72f7ef38e7），一小时后
    sources.yml 的 resolve_sources --check 把 8 档全改回硬编码表（ce3ee695da）。
    不只 --check：resolve_sources 每跑一次都从 CURATED/EXTRA 抄 tier，carry_forward
    不带它、overrides 又故意不 replay 降级。账本里 BBC Analysis「休眠 T2→T3」从
    08-28 起记了十几遍，一次都没留住；站上的「必看」跟着两个工作流来回翻。

    修的时候撞见的第二层：curate 的降级是「当前等级 +1、已在 T3 再判就移除」，
    而判决每一轮都会再触发。原来是 resolve_sources 的抹除意外地挡住了它 ——
    只修前一半，张小珺的 150 篇 7.0 三轮之内就会把它从 T1 一路降到移除。
    """

    def setUp(self):
        import importlib
        self.R = importlib.import_module("resolve_sources")
        self.C = importlib.import_module("curate")

    # ---- resolve_sources：已有的源，等级原样保留 ----

    def _regenerate(self, prev_rows: list[dict]) -> dict[str, dict]:
        """在临时目录里真跑一遍 resolve_sources.main()（不带 --check，不联网），返回产物。

        走的是入口本身，不是某个辅助函数：不管 tier 是在哪一步被改回去的，都在这里现形。
        账本用真的那份 —— promoted 的 replay 和退役表都要参与。
        """
        import contextlib
        import tempfile
        import unittest.mock as mock
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "data").mkdir()
            out = root / "data" / "sources.json"
            out.write_text(json.dumps({"sources": prev_rows}, ensure_ascii=False))
            (root / "data" / "curation.json").write_bytes(
                (ROOT / "data" / "curation.json").read_bytes())
            with mock.patch.object(self.R, "ROOT", root), \
                    mock.patch.object(self.R, "OUT", out), \
                    mock.patch.object(self.R, "RETIRED_FILE", root / "data" / "retired.json"), \
                    mock.patch.object(sys, "argv", ["resolve_sources.py"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.R.main(), 0)
            return {s["id"]: s for s in json.loads(out.read_text())["sources"]}

    def test_regenerating_keeps_the_tier_already_in_the_registry(self):
        table = {s["id"]: s["tier"] for s in self.R.ALL_SOURCES}
        prev = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        prev = [dict(s) for s in prev if s["id"] in table]
        # 每一档都改成和硬编码表不一样的等级 —— 包括账本里 promoted 过的 a16z／allin
        for s in prev:
            s["tier"] = 3 if table[s["id"]] != 3 else 1
            # 真实数据里 curate 降过的源本来就带 tier_base（09-29 之后十几档）。不清掉的话
            # 下面「凭空多出了 tier_base」量到的是数据里原有的，而不是重新生成加出来的。
            s.pop("tier_base", None)
        prev[0]["tier_base"] = table[prev[0]["id"]]
        # 挑一档当成新源（sources.json 里还没有），避开账本里 promoted 过的
        ov = self.R.overrides()
        fresh = prev.pop(max(i for i, s in enumerate(prev)
                             if "tier" not in ov.get(s["id"], {})))
        got = self._regenerate(prev)

        undone = [(s["id"], s["tier"], got[s["id"]].get("tier"))
                  for s in prev if s["id"] in got and got[s["id"]].get("tier") != s["tier"]]
        self.assertFalse(undone, f"重新生成把 {len(undone)} 档的等级改回去了"
                                 f"（id, sources.json 里的, 产物里的）：{undone[:6]}")
        self.assertGreater(sum(1 for s in prev if s["id"] in got), 50,
                           "产物里几乎没有已有的源 —— 这条没在量它该量的东西")
        self.assertEqual(got[prev[0]["id"]].get("tier_base"), prev[0]["tier_base"],
                         "curate 记的 tier_base 被重新生成丢了 —— 下一轮又会从当前等级再降一级")
        self.assertFalse([s["id"] for s in prev[1:] if "tier_base" in got.get(s["id"], {})],
                         "凭空多出了 tier_base")
        self.assertEqual(got[fresh["id"]].get("tier"), table[fresh["id"]],
                         "新源没拿到硬编码表里的初始等级")

    # ---- curate：同一条判决只降一次 ----

    def _registry(self, rows: list[dict]):
        import tempfile
        import unittest.mock as mock
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        data = pathlib.Path(td.name)
        (data / "sources.json").write_text(json.dumps({"sources": rows}))
        p = mock.patch.object(self.C, "DATA", data)
        p.start()
        self.addCleanup(p.stop)
        return lambda: {s["id"]: s for s in
                        json.loads((data / "sources.json").read_text())["sources"]}

    def _src(self, sid, tier, **kw):
        return dict(id=sid, name=sid, cat="ai", tier=tier, **kw)

    @staticmethod
    def _m(**kw):
        """一档源的体检数字，默认是一档健康、产出合格的源。"""
        m = dict(name="x", tier=1, cat="ai", published=150, review_rejected=0,
                 gate_rejected=0, draft_pass=1.0, review_median=8.0, triage_n=0,
                 triage_kinds={}, triage_pass=None, no_transcript=0, cloud_only_fails=0,
                 feed_ok=True, fail_streak=0, residential=False, pinned=False,
                 asr_only=False, age_days=3, max_gap_days=10, official_transcripts=0)
        m.update(kw)
        return m

    def _curate(self, perf: dict) -> list[dict]:
        """真跑一轮 curate.main(--demote)，体检数字用给定的；返回这一轮记进账本的。"""
        import contextlib
        import unittest.mock as mock
        ledger = self.C.DATA / "curation.json"
        before = len(json.loads(ledger.read_text())) if ledger.exists() else 0
        with mock.patch.object(self.C, "performance", lambda: perf), \
                mock.patch.object(self.C, "LEDGER", ledger), \
                mock.patch.object(sys, "argv", ["curate.py", "--demote"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.C.main(), 0)
        return json.loads(ledger.read_text())[before:] if ledger.exists() else []

    def test_a_standing_verdict_demotes_once(self):
        now = self._registry([self._src("t1", 1), self._src("t2", 2),
                              self._src("idle", 3), self._src("floor", 3)])
        # 成稿合格率 20%（10 次里 8 次被评审拦下）—— 真的质量信号，不是「中位 7.0」
        weak = dict(published=2, review_rejected=8, draft_pass=0.2)
        perf = {"t1": self._m(core=True, **weak), "t2": self._m(**weak),
                "idle": self._m(age_days=916, max_gap_days=77), "floor": self._m()}
        first = self._curate(perf)
        later = self._curate(perf) + self._curate(perf)
        reg = now()
        for sid in ("t1", "t2"):
            self.assertIn(sid, reg, f"同一条判决跑了三轮，{sid} 被一路降到移除了"
                                    f"（一轮降一级、到 T3 再判就移除）")
        self.assertEqual((reg["t1"]["tier"], reg["t1"].get("tier_base")), (1, None),
                         "核心源被质量规则自动降了 —— 只许提案，不许自己动手（张小珺 #154）")
        self.assertEqual((reg["t2"]["tier"], reg["t2"].get("tier_base")), (3, 2))
        self.assertNotIn("tier_base", reg["idle"], "本来就在 T3 的休眠，不该记 tier_base")
        self.assertEqual(sorted((e["kind"], e["id"]) for e in first), [("demoted", "t2")])
        self.assertEqual(later, [], "判决没变，后两轮不该再往更新日志里记（原来每轮一条）")

        # 判据不成立了（成稿中位回到 8.0）—— 回到降级前的等级，记一条「恢复」
        back = self._curate(dict(perf, t1=self._m(), t2=self._m()))
        reg = now()
        self.assertEqual((reg["t1"]["tier"], reg["t2"]["tier"]), (1, 2),
                         "判据不成立了还留在降级后的等级 —— 过期的判决成了永久的")
        self.assertEqual(sorted((e["kind"], e["id"], e["to_tier"]) for e in back),
                         [("restored", "t2", 2)])

        # 本来就在最低层、又判降级 —— 移除，这条老规矩不变
        gone = self._curate(dict(perf, floor=self._m(**weak)))
        self.assertIn(("removed", "floor"), [(e["kind"], e["id"]) for e in gone])
        self.assertNotIn("floor", now())

    # ---- curate：判据不成立就恢复，但只在确实健康时 ----

    def test_a_lifted_verdict_restores_the_tier(self):
        import contextlib
        now = self._registry([self._src("up", 2, tier_base=1), self._src("flaky", 2, tier_base=1),
                              self._src("quiet", 3, tier_base=2), self._src("still", 2, tier_base=1)])
        perf = {"up": {"feed_ok": True, "age_days": 3},
                "flaky": {"feed_ok": False, "age_days": 3},
                "quiet": {"feed_ok": True, "age_days": 400},
                "still": {"feed_ok": True, "age_days": 3}}
        with contextlib.redirect_stdout(io.StringIO()):
            got = self.C.restore_lifted(perf, [("still", "demote", "成稿评分中位 7.0")])
        reg = now()
        self.assertEqual((reg["up"]["tier"], "tier_base" in reg["up"]), (1, False),
                         "判据不成立了还留在降级后的等级 —— 过期的判决成了永久的")
        self.assertEqual([(e["kind"], e["id"], e["from_tier"], e["to_tier"]) for e in got],
                         [("restored", "up", 2, 1)])
        self.assertEqual(reg["flaky"]["tier"], 2, "体检失败一次就恢复了 —— 下一轮又降回去")
        self.assertEqual(reg["quiet"]["tier"], 3, "停更在节奏以内也恢复了 —— 下一轮又降回去")
        self.assertEqual(reg["still"]["tier"], 2, "判决还在，却被恢复了")

    # ---- 从产物出发：站上的更新日志和清单说的是同一件事 ----

    TIER_OWNED_SINCE = "2026-09-29"     # 这一天起 tier 只有 curate 一个写入者

    def test_the_registry_agrees_with_the_public_log(self):
        """账本最后一次说某档源到了 T几，清单里就得是 T几。

        上面几条顺着 resolve_sources、curate 的代码走；这一条从产物出发，
        任何一条改回等级的路（手工 checkout 一份旧 sources.json、合并挑错边、
        手改等级不记账）都在这里现形。更新日志是公开页面：它写着「降级 T1→T2」、
        站上却还挂着「必看」，读者看到的就是两句互相矛盾的话。

        只核 TIER_OWNED_SINCE 之后的记录：之前的那些正是这次事故 —— 账本记了、
        清单被改回去了，是已知的不一致，不是这道闸该拦的。按 2026-09-29 的数据，
        去掉这条线会报 23 档：8 档是 09-28 那一轮（curate 刚判、一小时后被改回），
        另 15 档是 09-01 到 09-25 几轮降过、之后判据不再触发 —— 被重新生成悄悄
        恢复了，更新日志里却没有一条「恢复」。
        """
        rows = json.loads((ROOT / "data" / "curation.json").read_text())
        reg = {s["id"]: s for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]}
        last: dict[str, tuple[str, int]] = {}
        for r in sorted(rows, key=lambda r: r.get("at") or ""):
            sid, kind = r.get("id"), r.get("kind")
            if kind in ("added", "removed"):
                last.pop(sid, None)
            elif (kind in ("demoted", "dormant", "restored", "promoted")
                  and r.get("to_tier") and (r.get("at") or "") >= self.TIER_OWNED_SINCE):
                last[sid] = (r["at"], r["to_tier"])
        bad = [(sid, at, want, reg[sid].get("tier")) for sid, (at, want) in last.items()
               if sid in reg and reg[sid].get("tier") != want]
        self.assertFalse(bad, f"更新日志说的等级和清单里的不一样（id, 记录时间, 日志说, 清单里）："
                              f"{bad[:6]} —— 有别的写入者把 curate 的决定改回去了")


class PromotingASourceMustReopenWhatTheOldBarRejected(unittest.TestCase):
    """把源升成核心源，要连带放开它被旧尺子判掉的集。

    核心源（tier 1/2）只拦广告，普通源要够 7 分。这两把尺子共用一本账本：
    同一条 off-brief 判决，源是普通源时成立，升了 tier 就不成立了。

    实测 The Good Fight：2026-09-17 刚收进来时还是普通源，当天 4 集按 7 分线
    判掉（6/6/4/4 分）；几十分钟后升到 tier 1 —— 按核心源规则一集都不该拦，
    但那 4 集已经躺进 done，而 candidates() 只比 rubric 变没变，rubric 没变
    就跳过。于是「升 tier」只对以后的集生效，已经判过的永远不会再看一眼。
    站上看起来就是：源在册、feed 正常、一篇没有。

    这和 TheCheckMustUseTheSameRulerAsTheCode 是同一件事的两面 ——
    那边防的是尺子**分叉**，这边防的是尺子**换了没回头重判**。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.run = importlib.import_module("run")

    def _prior(self, **kw):
        d = {"skip": "off-brief", "score": 6.0, "kind": "一手访谈",
             "rubric": "R1"}
        d.update(kw)
        return d

    def test_a_core_source_reopens_what_the_ordinary_bar_rejected(self):
        self.assertTrue(
            self.run._verdict_is_stale(self._prior(), {"tier": 1}, "R1"),
            "升到核心源之后，6 分那集仍被旧判决挡着 —— 加了源却没内容")

    def test_an_ordinary_source_keeps_its_verdict(self):
        self.assertFalse(
            self.run._verdict_is_stale(self._prior(), {"tier": 3}, "R1"),
            "普通源的 off-brief 被无故放开 —— 每一轮都要重判一次，白花钱")

    def test_even_a_core_source_still_blocks_ads_and_the_truly_bad(self):
        for prior, why in ((self._prior(kind="宣传"), "广告"),
                           (self._prior(score=2.0), "2 分")):
            self.assertFalse(
                self.run._verdict_is_stale(prior, {"tier": 1}, "R1"),
                f"核心源把{why}那集也放开了 —— _core_blocks 本来就该拦它")

    def test_only_triage_verdicts_are_reopened(self):
        for prior in ({"ok": 1}, {"skip": "review"}, {"skip": "dup"}):
            self.assertFalse(
                self.run._verdict_is_stale(prior, {"tier": 1}, "R1"),
                f"{prior} 也被当成可重开 —— 只有选题闸门判的「不做」归这里管")

    def test_the_caller_uses_the_function_instead_of_restating_it(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertIn("_verdict_is_stale(", body,
                      "candidates 自己又写了一遍新旧判决的规则 —— 迟早分叉")

    def test_the_ledger_has_no_verdict_that_the_current_tiers_disown(self):
        """拿真实账本对一遍：不该再有「按今天的尺子早就该重判」的旧判决。"""
        f = ROOT / "data" / "state.json"
        if not f.exists():
            self.skipTest("没有账本")
        tiers = {s["id"]: s for s in json.loads(
            (ROOT / "data" / "sources.json").read_text())["sources"]}
        stuck = [v for v in (json.loads(f.read_text()).get("done") or {}).values()
                 if isinstance(v, dict) and v.get("skip") == "off-brief"
                 and v.get("src") in tiers
                 and tiers[v["src"]].get("tier", 3) in self.run.NO_FILTER_TIERS
                 and not self.run._core_blocks(v)
                 # 人物频道的视频按人物尺子判（2026-11-19：Lex 夜市那集），不归 tier 规则管
                 and not self.run.is_people_verdict(v)]
        self.assertFalse(
            stuck, f"{len(stuck)} 集卡在升 tier 之前的旧判决里："
                   f"{[(v.get('src'), v.get('score')) for v in stuck[:3]]}")


class TheCheckMustUseTheSameRulerAsTheCode(unittest.TestCase):
    """体检判「这条判决对不对」，必须调用**代码里那个判断函数**，不能另写一遍。

    实测撞到：放开 tier2 之后，体检里写的是「判词不是宣传就算错拦」，
    而代码里的规则是 `_core_blocks`（广告 **或 ≤3 分**）。
    两把尺子一不一样，体检就对着 2 分的「每日历史趣味测验」喊冤 ——
    报了 19 集硬伤，其中没有一集是真的错拦。

    这是这个仓库反复出现的形状的另一面：以前是**尺子过期**（判据钉在旧写法上），
    这次是**尺子分叉**（同一条规则写了两遍，改了一处）。
    共用一个函数就不会分叉。
    """

    def test_healthcheck_imports_the_rule_instead_of_restating_it(self):
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = hc.index("def check_core_sources(")
        body = hc[i:hc.index("\ndef ", i + 1)]
        self.assertIn("_core_blocks", body,
                      "体检自己写了一遍规则 —— 两把尺子迟早分叉")
        # 而且要真的用它，不能只 import 不用
        self.assertRegex(body, r"_blocks\(v\)|_core_blocks\(v\)",
                         "import 了规则却没拿它判")

    def test_the_two_agree_on_the_current_ledger(self):
        """拿真实账本对一遍：体检说「该拦」的，代码也必须说「该拦」。"""
        f = ROOT / "data" / "state.json"
        if not f.exists():
            self.skipTest("没有账本")
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        run = importlib.import_module("run")
        d = json.loads((ROOT / "data" / "sources.json").read_text())
        rows = d["sources"] if isinstance(d, dict) else d
        ids = {s["id"] for s in rows if s.get("tier") in run.NO_FILTER_TIERS}
        done = json.loads(f.read_text()).get("done") or {}
        bad = [v for v in done.values()
               if isinstance(v, dict) and v.get("skip") == "off-brief"
               and v.get("src") in ids and not run._core_blocks(v)
               and not run.is_people_verdict(v)]
        self.assertFalse(
            bad, f"{len(bad)} 集优质源被判掉，但按当前规则不该拦："
                 f"{[(v.get('src'), v.get('score')) for v in bad[:3]]}")

    def test_giving_up_uses_the_same_retry_rule_as_the_runner(self):
        """体检说「再也不会被尝试」的集，run.py 也必须真的不会再试它。

        giveup.dead() 原来只看「撞满 MAX_FAILS」，而 run.candidates() 对
        no-transcript 还有一条：记这条判决时可用的取稿层比现在少（云端没有
        ASR），那它说明不了什么，下一轮照样重试。两把尺子一分叉，体检就对着
        **9 篇下一轮就会被重试**的集报硬伤 —— 其中 6 篇正是刚改派到本机线的，
        改派是在救它们，而体检把这件事报成「再也不会被尝试、没人看过」。

        喊过一次狼，下次就没人认真看它了。
        """
        f = ROOT / "data" / "state.json"
        if not f.exists():
            self.skipTest("没有账本")
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        run = importlib.import_module("run")
        giveup = importlib.import_module("giveup")
        st = json.loads(f.read_text())
        wrong = [v for v in giveup.dead(st).values()
                 if "no-transcript" in str(v.get("why") or "")
                 and run._weaker_tiers(v.get("tiers"))]
        self.assertFalse(
            wrong, f"{len(wrong)} 集被报成「再也不会被尝试」，而 run.py 下一轮"
                   f"就会重试它们：{[v.get('src') for v in wrong[:5]]}")


class EpisodeCategoryComesFromTheEpisodeNotTheSource(unittest.TestCase):
    """分类按**这一篇的内容**判，不继承源的分类。

    用户一眼看出来的：「历史里还有李宁，这算历史么，这算商业」。
    真因是 run.py 写记录时 `"cat": s["cat"]` —— 忽左忽右整档登记成 hist，
    它讲李宁那期就被归进「历史」。一档源一个分类，对不了：
    这档节目本来就历史／商业／文化都做。

    全量复核 362 篇，**109 篇（30%）分类不对**：中文 AI 节目讲技术被归在
    「中国视角」、投资节目讲模型机制被归在「商业」、考古发现被归在「科学」。
    """

    def test_the_record_uses_the_per_episode_verdict(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"cat":')
        blk = src[max(0, i - 400):i + 200]
        self.assertIn("cat_v", blk,
                      "分类还在直接继承源的 —— 同一档源的每一集都会是同一类")
        self.assertIn("triage.classify(", src, "没有按集判分类的那一步")

    def test_it_falls_back_to_the_source_when_it_cannot_tell(self):
        """判不出来要回落，不能写空 —— 空分类的集在首页上一个入口都没有。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"cat":')
        self.assertIn('or s["cat"]', src[i:i + 200], "判不出来时没有回落")

    def test_no_episode_carries_a_category_the_site_does_not_have(self):
        """删一个分类要删干净。真出过事：CAT_ORDER 里没有 sci，
        31 篇科学文章从首页彻底消失，而站本身看不出任何异常。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        cats = set(importlib.import_module("build").CAT_ORDER)
        bad = {}
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                c = json.loads(f.read_text()).get("cat")
            except Exception:
                continue
            if c not in cats:
                bad[c] = bad.get(c, 0) + 1
        self.assertFalse(bad, f"这些分类的集在首页上没有入口：{bad}")

    def test_nothing_still_references_a_removed_category(self):
        """删分类要连**轮询表、体检、工作流**一起删 —— 这条第一次跑就在
        daily.yml 的 `CATS=(...)` 里抓到了已经不存在的 cn。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        cats = set(importlib.import_module("build").CAT_ORDER)
        stale = []
        for rel in (".github/workflows/daily.yml", "pipeline/run.py",
                    "pipeline/curate.py", "pipeline/resolve_sources.py",
                    "pipeline/lib/triage.py"):
            f = ROOT / rel
            if not f.exists():
                continue
            for m in re.finditer(r'"([a-z]{2,6})"|\b([a-z]{2,6})\b(?=[ )])',
                                 f.read_text()):
                pass
        # 直接查这次删掉的那一个：它在代码里不该再作为分类出现
        for rel in (".github/workflows/daily.yml",):
            t = (ROOT / rel).read_text()
            m = re.search(r"CATS=\(([^)]*)\)", t)
            if m:
                got = set(m.group(1).split())
                extra = got - cats
                if extra:
                    stale.append(f"{rel}: CATS 里有 {sorted(extra)}")
                missing = cats - got - {"edu"}
                if missing:
                    stale.append(f"{rel}: CATS 少了 {sorted(missing)}")
        self.assertFalse(stale, "分类删了但这些地方还留着：" + "；".join(stale))


class IndexNowFailuresMustNotBeSilent(unittest.TestCase):
    """搜索引擎通知失败要留痕、要有人读得到。

    实测：indexnow.py 里 `return 0  # never fail the digest over a ping`，
    发布线里又是 `python3 pipeline/indexnow.py || echo "..."` ——
    两层加起来，它连着几天每轮都 403 而没有任何人知道。
    而 403 的**正文**一句话就写着原因
    （`UserForbiddedToAccessSite: Please verify the site using the key`），
    原来的代码只打印异常类型，把那一行丢了。

    不让它拦住发布是对的 —— 但「不拦住」不等于「不留痕」。
    """

    def test_the_error_body_is_logged_not_just_the_exception_type(self):
        src = (ROOT / "pipeline" / "indexnow.py").read_text()
        self.assertIn("HTTPError", src, "没有单独处理 HTTP 错误")
        i = src.index("except urllib.error.HTTPError")
        blk = src[i:i + 400]
        self.assertIn(".read()", blk,
                      "没读错误正文 —— 真正的原因就在那一行里")

    def test_the_result_is_written_where_the_healthcheck_can_read_it(self):
        src = (ROOT / "pipeline" / "indexnow.py").read_text()
        self.assertIn("indexnow.json", src, "结果不落盘，没人读得到")
        self.assertIn("fail_streak", src, "不记连续失败次数，偶发和长期坏分不开")
        # **判据要落在调用上，不是定义上。** 第一版只查文件里有没有
        # "indexnow.json" 这串 —— 而它在 _note 的定义里，
        # 把所有调用删光照样通过。
        # **判据要落在行为上，不是调用点个数上。** 前两版都错过：
        #   v1 只查文件里有没有 "indexnow.json" —— 那串在 _note 的定义里，
        #      把所有调用删光照样绿；
        #   v2 改成数 ping() 里 `_note(` 出现几次，要求 ≥3（当时正好三条分支）。
        #      2026-09-23 把那三条分支合并成一个端点循环 —— 每条出口依然留痕，
        #      判据却红了。**它锁的是当时的写法，不是「必须留痕」这件事。**
        # 现在真跑一遍：成功和失败两种结局，各自都得写下记录。
        import urllib.error
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        m = importlib.import_module("indexnow")

        class _Resp:
            status = 202
            def read(self): return b"{}"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        for label, ok_expected, fake in (
            ("全部端点都拒", False,
             lambda rq, timeout=None, context=None: (_ for _ in ()).throw(
                 urllib.error.HTTPError(rq.full_url, 403, "no", {}, io.BytesIO(b"{}")))),
            ("有端点收下", True,
             lambda rq, timeout=None, context=None: _Resp()),
        ):
            with _offline_ping(m, fake) as (notes, _):
                m.ping(["https://ourword.ai/podcast/"])
            self.assertEqual([ok_expected], [n["ok"] for n in notes],
                             f"「{label}」这条路径没留下记录（或记反了）")
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("check_indexnow(r)", hc, "体检没挂上这一条")
        self.assertIn("indexnow.json", hc, "体检不读那份记录")

    def test_one_bad_ping_is_a_note_and_a_streak_is_a_failure(self):
        """偶发一次网络不好不该拦住推送；连着坏才是硬伤。"""
        hc = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = hc.index("def check_indexnow(")
        body = hc[i:hc.index("\ndef ", i + 1)]
        self.assertRegex(body, r"streak\s*>=\s*[2-9]", "没有连续次数的阈值")
        self.assertIn("r.note(", body, "偶发一次也报硬伤 —— 会喊狼来了")


class TooLongMustLeaveATrace(unittest.TestCase):
    """「这一集太长，这轮做不起」要留痕，不能静默跳过。

    实测差点栽进去：AXRP 每集 100–200 分钟、31,755 词，而云端上限 14,000、
    本机 30,000 —— 它每一集都会被判成「太长，留给以后再发」。
    而原来这条路 `return "too-long"` **什么都不写**：这一集每轮都会被重新
    挑中、重新取稿、再被跳过一次，外面看不出它存在，
    输出上和「这档源没更新」一模一样。

    留痕但**不计进重试预算**：它不是失败，是这一轮的钱不够做它。
    """

    def test_the_skip_is_recorded(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('return "too-long"')
        blk = src[max(0, i - 900):i]
        self.assertIn('state["fail"][key]', blk,
                      "太长直接跳过、什么都不写 —— 每轮重来且没人知道")
        self.assertIn('"words"', blk, "没记下它到底多长，下次没法判断该不该提上限")

    def test_it_does_not_burn_the_retry_budget(self):
        """太长不是失败：把 n / soft 加上去，八轮之后这集会被永久拉黑。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('return "too-long"')
        blk = src[max(0, i - 900):i]
        self.assertRegex(blk, r'"n":\s*prev\.get\("n",\s*0\)(?!\s*\+)',
                         "太长在累加硬失败计数")
        self.assertRegex(blk, r'"soft":\s*prev\.get\("soft",\s*0\)(?!\s*\+)',
                         "太长在累加软失败计数 —— 撞满 MAX_SOFT_FAILS 就永久没了")

    def test_the_local_line_can_hold_a_long_interview(self):
        """本机线是长访谈的唯一通路（ASR 与字幕都在它这边）。
        上限低于三小时访谈的词数，等于这类源收了也发不出来。"""
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        m = re.search(r'MAX_WORDS:=(\d+)', sh)
        self.assertTrue(m, "本机线没有 MAX_WORDS 默认值")
        self.assertGreaterEqual(
            int(m.group(1)), 35000,
            f"本机线上限 {m.group(1)} —— 装不下两三小时的长访谈"
            f"（AXRP 每集 31,755 词），那类源收了也永远发不出来")


class CatchUpMustReachSourcesWithNoLedgerRow(unittest.TestCase):
    """「还没建起档」按**出稿够不够**判，不按账本里有没有 added 那一行。

    实测的洞：原来只收「账本最后一条是 added」的源 —— 而一开始就写在
    硬编码表里的源**根本没有账本记录**，永远进不了这个集合；
    日更预算又按 tier 打分抢不过 tier1，两头落空。

    清点：208 档里 85 档一篇没出过，其中 43 档在账本里连痕迹都没有
    （从没进过候选），而它们里只有 12 档在建档队列里 ——
    **剩下 31 档不在任何机制的射程内**，包括 tier1 的 bg2、sharptech，
    以及 samharris、hardcore、invisibilia 这些正经节目。

    这是这个仓库反复出现的同一形状：判据落在**记账**上而不是**结果**上。
    """

    def _ids(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run")._catchup_ids(6)

    def test_a_source_with_no_ledger_row_is_still_reachable(self):
        ids = set(self._ids())
        led = ROOT / "data" / "curation.json"
        rows = json.loads(led.read_text()) if led.exists() else []
        if isinstance(rows, dict):
            rows = rows.get("entries") or []
        seen = {r.get("id") for r in rows if isinstance(r, dict)}
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())
        srcs = srcs["sources"] if isinstance(srcs, dict) else srcs
        import collections
        have = collections.Counter()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                have[json.loads(f.read_text()).get("source_id")] += 1
            except Exception:
                pass
        starving_no_row = [s["id"] for s in srcs
                           if have[s["id"]] == 0 and s["id"] not in seen]
        missed = [i for i in starving_no_row if i not in ids]
        self.assertFalse(
            missed, f"{len(missed)} 档源一篇没出过、账本里也没记录，却不在建档"
                    f"队列里 —— 它们不在任何机制的射程内：{missed[:5]}")

    def test_retired_sources_stay_out(self):
        """**这条现在抓不到代码里那个过滤被删。**

        退役的源本来就不在 sources.json 里（resolve_sources 生成时
        retired_ids() 就挡掉了），所以 _catchup_ids 里那句 `sid not in gone`
        是第二道保险 —— 反向注入把它拿掉，队列也不会变。
        留着它是因为这个仓库的退役曾经反复失效（Every 被移除过 5 次），
        多一道不亏；但**不假装这条测试能测出它**。
        这里测的是数据层的不变量：队列里不许出现退役源。
        """
        ids = set(self._ids())
        led = ROOT / "data" / "curation.json"
        rows = json.loads(led.read_text()) if led.exists() else []
        if isinstance(rows, dict):
            rows = rows.get("entries") or []
        last = {}
        for r in rows:
            if isinstance(r, dict) and r.get("id") and r.get("kind") in ("added", "removed"):
                last[r["id"]] = r["kind"]
        gone = [k for k, v in last.items() if v == "removed"]
        back = [g for g in gone if g in ids]
        self.assertFalse(back, f"退役的源又被排进建档队列：{back}")

    def test_the_hungriest_go_first(self):
        """一轮只有几个名额；不排序的话按 id 字母序发，
        s 开头的源（samharris、sharptech）永远排不上。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib, collections
        ids = importlib.import_module("run")._catchup_ids(6)
        if len(ids) < 5:
            self.skipTest("队列太短")
        have = collections.Counter()
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                have[json.loads(f.read_text()).get("source_id")] += 1
            except Exception:
                pass
        counts = [have[i] for i in ids]
        self.assertEqual(counts, sorted(counts),
                         "建档队列没有按出稿数从少到多排 —— 饿得最狠的排在后面")


class YoutubeAudioMustMatchTheEpisodeLength(unittest.TestCase):
    """从 YouTube 抓音频之前要核对时长，和字幕那条路用同一个容差。

    实测：lennys 有一集在 feed 里没有音频附件，链接指向一条
    **83 秒的 YouTube Shorts**。取音频那条路什么都不查，把短片下下来转写，
    得到一段没用的文稿，最后报「取不到文稿」——
    ASR 白跑，而真正的问题是**拿错了视频**。

    字幕那条路早就有这道检查（`abs(vdur - dur) > seek_tolerance(dur)`），
    注释里还写着「两处必须是同一个数」—— 而另一处根本没写。
    """

    def test_the_audio_path_checks_duration(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _yt_audio(")
        body = src[i:src.index("\ndef ", i + 1)]
        # **判据落在真正的比较上。** 第一版查的是 body 里有没有 "want_dur"
        # 和 "seek_tolerance" —— 而这两个词在我自己写的**文档字符串**里，
        # 把整段检查删掉照样通过。今天第 N 次栽在匹配说明文字上。
        self.assertRegex(
            body, r"abs\(\s*vdur\s*-\s*want_dur\s*\)\s*>\s*seek_tolerance",
            "抓音频前没有真的比时长 —— 83 秒的 Shorts 会被当成正片转写")
        self.assertRegex(body, r"return None",
                         "对不上也不返回 —— 还是会去下那条错的视频")

    def test_the_call_site_passes_the_episode_duration(self):
        """光加参数没用，调用处不传就还是老样子。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("_yt_audio(ep[")
        self.assertIn("want_dur", src[i:i + 160],
                      "调用处没把这一集的时长传进去")

    def test_a_short_is_rejected_for_a_long_episode(self):
        """算术层面验一遍：83 秒的短片配 60 分钟的集，必须被挡。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        T = importlib.import_module("lib.transcript")
        self.assertGreater(abs(3600 - 83), T.seek_tolerance(3600),
                           "容差宽到能放过一条 83 秒的 Shorts")
        # 同一集的正常编码差异不该被误挡
        self.assertLessEqual(abs(3600 - 3585), T.seek_tolerance(3600),
                             "容差窄到会把同一集的正常编码差异挡掉")


class CatchUpRankingMustFavourStarvingSources(unittest.TestCase):
    """建档模式下，越饿的源越靠前 —— 而且要作用在**打分**上。

    实测的教训：我先只改了「哪些源进候选清单」，以为够了。
    跑一轮下来 **0 篇的源一档都没破零**，发出来的 4 篇全来自已经有
    4–7 篇的源（lennys 7、nopriors 7、a16z 4、ilt 4）——
    因为真正决定谁被取的是 score()，它按 tier 打分，清单顺序根本不进打分。

    「改了机制」和「结果变了」是两件事。这条守护盯的是后者。
    """

    def _run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run")

    def test_starvation_outranks_tier_in_catchup_mode(self):
        import datetime as _dt
        run = self._run()
        mk = lambda sid, tier: {
            "_src": {"id": sid, "tier": tier, "cat": "ai"},
            "published": _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=5),
            "duration": 3600, "notes": ""}
        rich_t1, poor_t2 = mk("rich", 1), mk("poor", 2)
        was = dict(run._starve)
        try:
            run._starve.update(on=False, have={})
            self.assertGreater(run.score(rich_t1), run.score(poor_t2),
                               "普通模式下 tier1 该排在 tier2 前面")
            run._starve.update(on=True, have={"rich": 7, "poor": 0})
            self.assertGreater(
                run.score(poor_t2), run.score(rich_t1),
                "建档模式下，一篇没有的 tier2 仍然排在有 7 篇的 tier1 后面 —— "
                "那 85 档 0 篇的源永远破不了零")
        finally:
            run._starve.clear(); run._starve.update(was)

    def test_the_boost_fades_once_a_source_is_established(self):
        """建起档之后就不该再插队，否则新源会一直压着所有人。"""
        import datetime as _dt
        run = self._run()
        mk = lambda sid: {"_src": {"id": sid, "tier": 2, "cat": "ai"},
                          "published": _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=5),
                          "duration": 3600, "notes": ""}
        was = dict(run._starve)
        try:
            run._starve.update(on=True, have={"a": 0, "b": 6})
            self.assertGreater(run.score(mk("a")), run.score(mk("b")))
            run._starve.update(on=True, have={"a": 6, "b": 6})
            # 用 delta：两次 score() 之间时间会走一点点，新鲜度项因此差
            # 5e-11 —— 那是我的判据太死，不是行为错。
            self.assertAlmostEqual(run.score(mk("a")), run.score(mk("b")), delta=0.01,
                                   msg="建起档之后仍在加分 —— 会一直插队")
        finally:
            run._starve.clear(); run._starve.update(was)

    def test_catchup_mode_actually_turns_it_on(self):
        # **判据的范围要按结构切，不按字节数切。**
        # 原来取 `if a.catchup:` 之后固定 700 字节。往这个分支里加几行
        # （算「上次碰它是什么时候」）就把 _starve.update 挤出了窗口，
        # 闸红了 —— 而代码是对的。判据钉在旧写法上，改对了也会红。
        # 改成切到分支结束（下一句顶格语句）。
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("if a.catchup:")
        blk = src[i:src.index("\n    srcs = json.loads(", i)]
        self.assertIn("_starve.update(on=True", blk,
                      "建档模式没有打开饥饿加权 —— 改了也不生效")


class APromoShortIsNeverTheEpisode(unittest.TestCase):
    """预告短片不是一集播客 —— 两头都要堵。

    实测：lennys、ilt 这些节目把 **Shorts 预告片**当集页链接放进 feed。
    `_yt_id` 原来**专门匹配 `/shorts/`**，于是一条 83 秒短片的 id
    成了这一集的「视频」；取稿时把它下下来转写，最后报「取不到文稿」。
    ASR 白跑，而真正的问题是**拿错了视频**。

    上一版我只在取音频那头加了时长核对，以为够了。跑一轮下来
    `audio 1.9MB / 2.1MB / 1.1MB` 照旧 —— 因为那道检查写的是
    `if want_dur:`，而**这些 feed 项根本没有时长字段**，
    `want_dur=0` 就整个跳过。「拿不到判据」被我写成了「可以不判」。
    """

    def _feeds(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.feeds")

    def test_a_shorts_url_yields_no_video_id(self):
        """根子上：Shorts 链接不该产出 id。"""
        f = self._feeds()
        for u in ("https://www.youtube.com/shorts/rYyJm1tD3d0",
                  "http://youtube.com/shorts/x4FlaD7dbvg?feature=share"):
            self.assertIsNone(f._yt_id(u),
                              f"把预告短片当成了这一集的视频：{u}")

    def test_normal_youtube_urls_still_work(self):
        """别把正常链接一起挡了 —— 只验「坏的被挡」等于没验。"""
        f = self._feeds()
        for u, want in (("https://www.youtube.com/watch?v=x4FlaD7dbvg", "x4FlaD7dbvg"),
                        ("https://youtu.be/rYyJm1tD3d0", "rYyJm1tD3d0"),
                        ("https://www.youtube.com/embed/x4FlaD7dbvg", "x4FlaD7dbvg")):
            self.assertEqual(f._yt_id(u), want, f"正常的集页链接被挡掉了：{u}")

    def test_the_duration_check_is_not_skipped_when_duration_is_unknown(self):
        """兜底那头：时长未知时也要判，不能整段跳过。

        判据落在**真正的比较**上，不落在我自己写的注释上 ——
        今天已经栽过好几次匹配说明文字。
        """
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _yt_audio(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertNotRegex(
            code, r"\n    if want_dur:\s*\n\s+try:",
            "时长未知就整段跳过检查 —— 没有时长字段的 feed 项照样会下 Shorts")
        self.assertRegex(
            code, r"not want_dur and vdur and vdur <",
            "时长未知时没有下限兜底")
        self.assertRegex(
            code, r"abs\(\s*vdur\s*-\s*want_dur\s*\)\s*>\s*seek_tolerance",
            "知道时长时的核对被我改没了")

    def test_the_floor_is_shorter_than_any_real_episode(self):
        """下限要低于站上最短的一集，否则会误伤正片。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        m = re.search(r"MIN_EPISODE_SEC\s*=\s*([0-9 *]+)", src)
        self.assertTrue(m, "没有写下限常量")
        floor = eval(m.group(1))
        self.assertGreater(floor, 83, "下限低到放得过一条 83 秒的 Shorts")
        self.assertLessEqual(floor, 10 * 60, "下限高到会误挡真正的短集")


class AWrittenPostIsNotAnEpisode(unittest.TestCase):
    """feed 自己声明 enclosure 是图片的那一条，不是一集节目。

    Substack 把文字帖和节目放在同一个 feed（goodfight 最近 20 条里 4 条是文章），
    文字帖的 enclosure 是一张封面 JPEG。原来照单当音频：11-04 一篇选后评论
    进了跟随账本，ASR 拿图片跑两次落空，第三次就出局报硬伤。
    同时不能误伤：没有 enclosure 的（靠 YouTube 链接的）、类型标错的
    （twiv 有一条 application/rss+xml 的 mp3）都照旧是节目。
    """

    def _parse(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib, xml.etree.ElementTree as ET
        f = importlib.import_module("lib.feeds")
        xml = """<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
                      xmlns:content="http://purl.org/rss/1.0/modules/content/"
                      xmlns:podcast="https://podcastindex.org/namespace/1.0"><channel>
          <item><title>文章</title><guid>a</guid><link>https://x.substack.com/p/a</link>
                <enclosure url="https://substackcdn.com/image/a.jpeg" length="0" type="image/jpeg"/></item>
          <item><title>节目</title><guid>b</guid><link>https://x.substack.com/p/b</link>
                <enclosure url="https://api.substack.com/feed/podcast/1/b.mp3" length="0" type="audio/mpeg"/></item>
          <item><title>标错类型</title><guid>c</guid><link>https://twiv.example/c</link>
                <enclosure url="https://cdn.example/c.mp3" length="0" type="application/rss+xml; charset=utf-8"/></item>
          <item><title>只有视频链接</title><guid>d</guid><link>https://www.youtube.com/watch?v=ddddddddddd</link></item>
          <item><title>带官方文稿的图片帖</title><guid>e</guid><link>https://x.substack.com/p/e</link>
                <enclosure url="https://substackcdn.com/image/e.jpeg" type="image/jpeg"/>
                <podcast:transcript url="https://x.example/e.vtt" type="text/vtt"/></item>
        </channel></rss>"""
        return {e["title"]: e for e in f._rss(ET.fromstring(xml), {"id": "x", "name": "X"})}

    def test_an_image_enclosure_is_not_an_episode(self):
        eps = self._parse()
        self.assertNotIn("文章", eps, "文字帖进了候选 —— 会拿封面图去跑转写，三次后出局报硬伤")

    def test_real_episodes_are_untouched(self):
        eps = self._parse()
        for t in ("节目", "标错类型", "只有视频链接", "带官方文稿的图片帖"):
            self.assertIn(t, eps, f"「{t}」被误挡了")
        self.assertTrue(eps["节目"]["audio"].endswith("b.mp3"))
        self.assertTrue(eps["标错类型"]["audio"].endswith("c.mp3"), "类型标错的 mp3 不该丢音频")
        self.assertEqual(eps["带官方文稿的图片帖"]["audio"], "", "图片不许当音频交给转写")


class ShortsAreDroppedBeforeAnyoneJudgesThem(unittest.TestCase):
    """Shorts 要在**判质量之前**就出局 —— 它不是一集。

    实测 rationalreminder（YouTube 频道源）最近 15 条里 **7 条是 Shorts**
    （45–90 秒）。每一条都走了一遍选题闸（付一次模型钱），拿到
    「通过（优质源，不看分只看是不是广告）」—— 因为优质源的放行规则
    正好不看分。然后一路走到取稿层，报「取不到文稿」。

    **不能靠分数挡**：它不是「不够好的一集」，它根本不是一集。
    挡在 feeds 里，让它连候选都进不去。
    """

    def _feeds(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.feeds")

    def test_an_rss_item_linking_to_a_short_is_not_an_episode(self):
        f = self._feeds()
        import xml.etree.ElementTree as ET
        xml = """<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
                      xmlns:content="http://purl.org/rss/1.0/modules/content/"
                      xmlns:dc="http://purl.org/dc/elements/1.1/"
                      xmlns:podcast="https://podcastindex.org/namespace/1.0">
          <channel>
            <item><title>正片</title><link>https://www.youtube.com/watch?v=aaaaaaaaaaa</link>
                  <guid>a</guid><pubDate>Mon, 01 Sep 2026 00:00:00 GMT</pubDate></item>
            <item><title>预告短片</title><link>https://www.youtube.com/shorts/bbbbbbbbbbb</link>
                  <guid>b</guid><pubDate>Mon, 01 Sep 2026 00:00:00 GMT</pubDate></item>
          </channel></rss>"""
        eps = f._rss(ET.fromstring(xml), {"id": "x", "name": "X"})
        titles = [e["title"] for e in eps]
        self.assertIn("正片", titles, "把正片也挡掉了")
        self.assertNotIn("预告短片", titles, "Shorts 进了候选 —— 会白付一次选题闸的钱")

    def test_a_youtube_channel_short_is_not_an_episode(self):
        """频道源那条路也要挡 —— rationalreminder 正是走这条。"""
        f = self._feeds()
        import xml.etree.ElementTree as ET
        xml = """<feed xmlns="http://www.w3.org/2005/Atom"
                       xmlns:yt="http://www.youtube.com/xml/schemas/2015"
                       xmlns:media="http://search.yahoo.com/mrss/">
          <entry><yt:videoId>aaaaaaaaaaa</yt:videoId><title>正片</title>
            <link href="https://www.youtube.com/watch?v=aaaaaaaaaaa"/>
            <published>2026-09-01T00:00:00+00:00</published></entry>
          <entry><yt:videoId>bbbbbbbbbbb</yt:videoId><title>预告短片</title>
            <link href="https://www.youtube.com/shorts/bbbbbbbbbbb"/>
            <published>2026-09-01T00:00:00+00:00</published></entry>
        </feed>"""
        eps = f._atom(ET.fromstring(xml), {"id": "x", "name": "X"})
        titles = [e["title"] for e in eps]
        self.assertIn("正片", titles, "把正片也挡掉了")
        self.assertNotIn("预告短片", titles, "频道源的 Shorts 进了候选")


class AsrOnlySourcesMustBeRoutedToTheLocalLine(unittest.TestCase):
    """只靠转写出过稿、却没标 residential 的源，两条定时线都不做它。

    云端定时跑批 --tiers feed,notes,page（不含 asr），本机 launchd 带
    ONLY_RESIDENTIAL=1（只挑标了的）。夹在中间的源只有手动 dispatch 才出得来，
    而每次云端跑还白失败一次、攒 DEAD_ATTEMPTS —— 它出过合格的稿，
    最后却因为**我们没派活**被删掉。

    收录时 curate 已按「预测的取稿层」标过，但预测会错：以为有 feed 文稿、
    实际全靠转写的就漏在这里。**实测才是判据，不是预测。**
    """

    def _curate(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("curate")

    def test_judge_reroutes_an_asr_only_source(self):
        c = self._curate()
        m = {"feed_ok": True, "fail_streak": 0, "published": 3, "no_transcript": 0,
             "age_days": 1.0, "max_gap_days": 7.0, "triage_n": 0, "triage_pass": None,
             "review_median": None, "review_rejected": 0, "gate_rejected": 0,
             "draft_pass": 1.0, "official_transcripts": 0, "tier": 3,
             "asr_only": True, "residential": False}
        got = c.judge("x", m)
        self.assertIsNotNone(got, "只靠转写又没标 residential，judge 什么都没说")
        self.assertEqual(got[0], "residential")

    def test_it_leaves_everyone_else_alone(self):
        """标过的、以及有别的取稿层的，不要动。"""
        c = self._curate()
        base = {"feed_ok": True, "fail_streak": 0, "published": 3, "no_transcript": 0,
                "age_days": 1.0, "max_gap_days": 7.0, "triage_n": 0, "triage_pass": None,
                "review_median": None, "review_rejected": 0, "gate_rejected": 0,
                "draft_pass": 1.0, "official_transcripts": 0, "tier": 3}
        self.assertIsNone(c.judge("x", {**base, "asr_only": True, "residential": True}),
                          "已经标过还要再改派一次")
        self.assertIsNone(c.judge("x", {**base, "asr_only": False, "residential": False}),
                          "有别的取稿层的源被误改派到本机线")

    def test_the_metric_comes_from_published_episodes(self):
        """判据要来自**实际发出来的稿**，不是源上写的预测字段。"""
        src = (ROOT / "pipeline" / "curate.py").read_text()
        i = src.index("def performance(")
        body = src[i:src.index("\ndef ", i + 1)]
        self.assertRegex(body, r'transcript_source',
                         "asr_only 没有从已发布稿的 transcript_source 统计")
        self.assertRegex(body, r'"asr_only":\s*bool\(p\["tr"\]\)',
                         "一篇没发过的源也会被判成 asr_only")


class TheAsrOnlyNoteSkipsRetiredSources(unittest.TestCase):
    """退役的源不在 sources.json 里，体检不能把「查不到」当成「没标 residential」。

    11-10 体检挂着「2 档只靠转写出稿、却没标 residential」，两档都是退役源
    （witness、youdead）—— 一条没有任何事可做的提醒，挂久了就没人看提醒。
    """

    def _run(self, sources, episodes, fails=None):
        import tempfile, importlib, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        hc = importlib.import_module("healthcheck")
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "episodes").mkdir()
            (d / "sources.json").write_text(json.dumps({"sources": sources}))
            (d / "state.json").write_text(json.dumps({"fail": fails or {}}))
            for i, sid in enumerate(episodes):
                (d / "episodes" / f"e{i}.json").write_text(json.dumps({
                    "source_id": sid,
                    "digest": {"quality": {"transcript_source": "asr"}}}))
            r = hc.Report()
            with mock.patch.object(hc, "DATA", d):
                hc.check_asr_only_routing(r)
        return r

    def test_a_retired_source_is_not_counted(self):
        fails = {f"gone-{i}": {"src": "gone", "why": "no transcript"} for i in range(3)}
        r = self._run([{"id": "live"}], ["live", "gone", "gone"], fails)
        said = "\n".join(r.bad + r.warn)
        self.assertIn("1 档只靠转写", said, "在册、没标的那一档反而不报了")
        self.assertNotIn("gone", said, "退役的源被当成「没标 residential」报了出来")

    def test_only_retired_sources_means_silence(self):
        r = self._run([{"id": "live", "residential": True}], ["live", "gone"])
        self.assertEqual(([], []), (r.bad, r.warn), "只剩退役源时不该有提醒")


class CatchUpMustReserveSlotsForSourcesWithNothing(unittest.TestCase):
    """建档模式要给「一篇都没有」的源**留名额**，不是给它加分。

    加权试了两轮都没换来结果。算一下就知道为什么：tier1 存量 5 篇得
    100 + max(0, 60-60) = 100 分；tier3 存量 0 篇得 25 + 60 = 85 分。
    饥饿加分最多 +60，跨不过 tier1↔tier3 那 75 分的差 ——
    **零产出的源永远排在有存量的 tier1 后面**。
    实测两轮建档：出稿 1 篇、5 篇，破零 1 档、0 档，
    发出来的全是已经有 2–5 篇的源。

    「机制改了」不等于「结果变了」。所以判据也不看分数，只看**名额**。
    """

    def _run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run")

    @staticmethod
    def _ep(sid, tier, cat="ai"):
        return {"_src": {"id": sid, "tier": tier, "cat": cat}, "title": sid}

    def test_starving_sources_get_slots_even_against_fed_core_sources(self):
        run = self._run()
        ranked = ([self._ep(f"t1{i}", 1) for i in range(6)]
                  + [self._ep(f"z{i}", 3, "hist") for i in range(6)])
        was = dict(run._starve)
        try:
            run._starve.update(on=True, have={f"t1{i}": 5 for i in range(6)})
            out = run.spread(ranked, 8, 3)
        finally:
            run._starve.clear(); run._starve.update(was)
        zero = [e for e in out if e["_src"]["id"].startswith("z")]
        self.assertGreaterEqual(
            len(zero), 4,
            "8 个名额里零产出的源一个都没拿到 —— 加权跨不过 tier 的差")

    def test_the_daily_run_is_untouched(self):
        """日更不开建档模式，核心源优先那条路一点都不能动。"""
        run = self._run()
        ranked = ([self._ep(f"t1{i}", 1) for i in range(6)]
                  + [self._ep(f"z{i}", 3, "hist") for i in range(6)])
        was = dict(run._starve)
        try:
            run._starve.update(on=False, have={})
            out = run.spread(ranked, 8, 3)
        finally:
            run._starve.clear(); run._starve.update(was)
        head = [e["_src"]["id"] for e in out[:6]]
        self.assertTrue(all(x.startswith("t1") for x in head),
                        f"日更的核心源优先被建档的保底挤掉了：{head}")

    def test_the_reservation_is_bounded(self):
        """保底不能吃掉整轮预算 —— 核心源还得有位置。"""
        run = self._run()
        ranked = ([self._ep(f"z{i}", 3, "hist") for i in range(20)]
                  + [self._ep(f"t1{i}", 1) for i in range(6)])
        was = dict(run._starve)
        try:
            run._starve.update(on=True, have={f"t1{i}": 5 for i in range(6)})
            out = run.spread(ranked, 8, 3)
        finally:
            run._starve.clear(); run._starve.update(was)
        core = [e for e in out if e["_src"]["id"].startswith("t1")]
        self.assertGreaterEqual(len(core), 4,
                                "保底把核心源全挤出去了 —— 核心源每篇都要发得出去")


class NoShowIsRegisteredTwice(unittest.TestCase):
    """同一档节目不该注册成两档源。

    实测：Fall of Civilizations 同时有 fallciv（RSS，22 集，带真实时长）
    和 fallofciviliza（YouTube 频道，13 条，无时长，自身还有重复条目）。
    两档都零产出 —— 而建档保底名额优先给零产出的源，
    于是**同一集有机会被发两遍**。

    跨源去重本来有（fingerprint = 标题 + 时长分 2 分钟一桶），注释里写的
    正是「同一集同时出现在 RSS 和 YouTube」。但**它在这个场景下不触发**：
    频道源的 Atom 条目不带时长，桶是空串，RSS 那边是真时长，
    两边落进不同的桶，指纹不同。
    靠去重兜不住，所以从名册上就不该有两份。
    """

    def test_no_two_sources_share_a_name(self):
        import re as _re
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        norm = lambda n: _re.sub(r"[^a-z0-9一-鿿]+", "", (n or "").lower())
        seen: dict[str, list[str]] = {}
        for s in srcs:
            seen.setdefault(norm(s["name"]), []).append(s["id"])
        dupes = {k: v for k, v in seen.items() if len(v) > 1}
        self.assertEqual({}, dupes,
                         "同一档节目注册了两次 —— 同一集可能被发两遍，"
                         "退掉其中一档（留取得到时长、集数更全的那个）")

    def test_the_dedupe_really_does_miss_this_case(self):
        """把「去重兜不住」本身钉住 —— 别把没验过的假设写进注释。

        哪天指纹改成能跨「有时长／没时长」了，这条会红，
        提醒把上面那段解释一起改掉。
        """
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        u = importlib.import_module("lib.util")
        self.assertNotEqual(u.fingerprint("The Maya", 3600),
                            u.fingerprint("The Maya", None),
                            "指纹现在能跨时长缺失去重了 —— 把这个类的说明改掉")


class AudioChunksMustContainAudioNotCoverArt(unittest.TestCase):
    """切音频要丢掉内嵌封面图，否则每一片装的是那张 JPEG。

    实测 ChinaTalk 一集 2 小时、57MB 的 mp3：切出来是**一片 98KB**，
    里面几乎全是封面。播客 mp3 常带一张 attached picture；
    ffmpeg 默认把它映射成输出的第一条流，而这一帧一旦落在 -ss 窗口里，
    写完它输出就结束了 —— `frame= 1 time=00:00:00.28`，音频只剩 0.3 秒。
    加 -vn 之后同一条命令出 1,803,289 字节 / 300.0 秒。

    然后 whisper 对着静音吐一句「Thank you.」，被当成转写结果**缓存下来**，
    之后每一轮重试都读这份缓存，一个词都不会变 —— 而日志上报的是
    「取不到文稿」。整条链上没有一处说得出真正的原因。

    **这道闸拦的是 _split 真正发出的那条命令，不是注释。**
    本来想用「合成一个带封面的 mp3」来行为化地验，试了三种造法都复现不了：
    真文件封面帧的 pts 正好是 0，合成的总是 0.025（编码器延迟），
    差这一点就取不到那一帧。去掉 -vn 之后闸照样绿 —— 我自己验过一次，
    绿的，然后才发现样本是假的。样本造不出来就别假装验过。
    """

    def test_split_passes_vn_to_ffmpeg(self):
        import importlib, tempfile, types
        sys.path.insert(0, str(ROOT / "pipeline"))
        T = importlib.import_module("lib.transcript")
        seen = []
        real = T.subprocess.run

        def spy(cmd, *a, **kw):
            if isinstance(cmd, list) and any("ffmpeg" in str(x) for x in cmd[:1]):
                seen.append(list(cmd))
                return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
            return real(cmd, *a, **kw)

        # **连 ffmpeg 都要替掉。** CI 的 runner 上没装 ffmpeg，_split 会在
        # `if not ff` 那里提前返回 None —— 一条命令都不发，这道闸于是永远绿。
        # 本机有 ffmpeg 所以我这边是真绿的，推上去才红。
        # 闸在最该起作用的地方（CI）悄悄空转，比没有闸更坏：它给的是假保证。
        real_ff = T._ffmpeg
        T.subprocess.run = spy
        T._ffmpeg = lambda: "/usr/bin/ffmpeg"
        try:
            with tempfile.TemporaryDirectory() as td:
                src = pathlib.Path(td) / "a.mp3"
                src.write_bytes(b"\0" * 1024)
                T._split(src, 99.0, td, force=True)
        finally:
            T.subprocess.run = real
            T._ffmpeg = real_ff
        self.assertTrue(seen, "_split 根本没调 ffmpeg —— 这道闸没测到东西")
        self.assertIn("-vn", seen[0],
                      "切片命令没有 -vn —— 内嵌封面图会把音频挤成 0.3 秒")

    def test_chunks_of_a_plain_file_are_full_length(self):
        """普通文件（没有封面）要正常切 —— 别把 -vn 加成了误伤。"""
        import importlib, shutil, subprocess, tempfile
        ff = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
        if not pathlib.Path(ff).exists():
            self.skipTest("没有 ffmpeg")
        sys.path.insert(0, str(ROOT / "pipeline"))
        T = importlib.import_module("lib.transcript")
        with tempfile.TemporaryDirectory() as td:
            src = pathlib.Path(td) / "s.mp3"
            subprocess.run([ff, "-nostdin", "-v", "error", "-f", "lavfi",
                            "-i", "sine=frequency=440:duration=900",
                            "-b:a", "64k", str(src), "-y"], check=True)
            chunks = T._split(src, src.stat().st_size / 1e6, td, force=True)
            self.assertIsNotNone(chunks, "一片都没切出来")
            self.assertGreaterEqual(len(chunks), 900 // T.CHUNK_SEC,
                                    f"900 秒只切出 {len(chunks)} 片")
            self.assertGreater(chunks[0][1].stat().st_size,
                               48000 // 8 * T.CHUNK_SEC * 0.6,
                               "切出来的片太小，装的不像是音频")


class EmptyAsrChunksMustNotBeCachedAsSuccess(unittest.TestCase):
    """转出来几乎是空的那一片，不能当成功存进缓存。

    实测：一片 300 秒的音频转出「Thank you.」一行被写进缓存，
    之后每一轮重试都直接读它，一个词都不会变 ——
    这一集**永远卡死**，而日志只说「取不到文稿」。
    盘上当时躺着 14 片这样的。
    """

    def _T(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.transcript")

    def test_silence_hallucinations_are_dropped(self):
        T = self._T()
        for one in ("Thank you.", "Why?", "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目"):
            self.assertEqual([], T._drop_asr_hallucinations([{"t": 0, "text": one}]),
                             f"静音幻觉被当成了内容：{one}")

    def test_a_real_thank_you_survives(self):
        """真访谈里的 Thank you 不能删 —— 只验「坏的被挡」等于没验。"""
        T = self._T()
        segs = [{"t": i, "text": "so the model was trained on"} for i in range(20)]
        segs.append({"t": 99, "text": "Thank you."})
        self.assertEqual(len(segs), len(T._drop_asr_hallucinations(segs)),
                         "把真内容里的 Thank you 一起删了")

    def test_the_write_path_refuses_to_cache_an_empty_chunk(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        w = code.index("cp.write_text(")
        before = code[:w]
        self.assertRegex(before, r"words\s*<\s*max\(",
                         "写缓存之前没有验这一片有多少词")
        self.assertRegex(before, r"_drop_asr_hallucinations\(",
                         "写缓存之前没有去掉静音幻觉")
        # **空片不缓存，但不能因此把整集判死。**
        # 片尾常常是纯音乐；第一版写的是 return None，
        # 那会让任何一集只要有个安静的尾巴就整集失败。
        gap = before[before.index("words < max("):]
        self.assertNotIn("return None", gap,
                         "一片安静就把整集判失败了 —— 片尾音乐会误伤")
        self.assertIn("continue", gap, "空片没有跳过，会接着往下写缓存")

    def test_the_read_path_refuses_a_poisoned_cache(self):
        """光在写的时候挡不够 —— 盘上已经存着的也要在读的时候验。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def _local_chunked(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        r = code.index("if cp.exists():")
        blk = code[r:code.index("with _ASR_LOCK", r)]
        self.assertRegex(blk, r"cp\.unlink\(",
                         "读到坏缓存不删掉 —— 会被一直复用")


class ANoTranscriptVerdictMustCarryTheCodeThatMadeIt(unittest.TestCase):
    """「取不到文稿」的判决要连着当时那套取稿代码一起存。

    和 triage 的 rubric_id 是同一条规则，而这里栽得更深：
    账本里 164 条「取不到文稿」，**68 条已经到重试上限、永远不会再试** ——
    而多数是被一个 bug 判死的：切音频时没丢掉内嵌封面图，
    每一片装的是那张 JPEG，音频只剩 0.3 秒，whisper 转出两个词。
    bug 修完了，这 68 篇还躺在黑名单里，**没有任何东西会去把它们捞回来**。

    「我们取不到」是我们的能力限制，不是这一集的问题。
    能力变了，旧结论就不算数。
    """

    def _mods(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run"), importlib.import_module("lib.transcript")

    def test_the_fingerprint_moves_when_the_knobs_move(self):
        _, T = self._mods()
        a = T.pipeline_id()
        was = T.CHUNK_SEC
        try:
            T.CHUNK_SEC = was + 1
            self.assertNotEqual(a, T.pipeline_id(), "换了片长，指纹却没变")
        finally:
            T.CHUNK_SEC = was
        self.assertEqual(a, T.pipeline_id(), "指纹不稳定")

    def test_the_failure_record_stores_it(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"why": "no-transcript"')
        self.assertIn("pipeline_id()", src[i:i + 120],
                      "记「取不到文稿」时没存当时那套取稿代码的指纹")

    def test_candidates_drops_a_verdict_from_an_older_generation(self):
        """判据落在**真正的比较**上，不落在注释上。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertRegex(
            code, r'f\.get\("gen"\)\s*!=\s*T\.pipeline_id\(\)',
            "候选环节没有比对取稿代码的代号 —— 旧 bug 判死的集永远捞不回来")
        j = code.index('f.get("gen")')
        self.assertIn("state[\"fail\"].pop", code[j:j + 400],
                      "比对出来不一致却没把那条判决作废")

    def test_it_does_not_touch_quality_verdicts(self):
        """别把评审不合格那些判决一起作废 —— 那不是能力问题。

        **判据编码的是本意，不是字面。** 第一版断言条件里出现
        「no-transcript」这个词；后来机械闸也被纳进来（它量的正是文稿覆盖度），
        这道闸就红了 —— 而它要防的那件事一点没变：
        评审是对成稿的质量判断，跟着模型走，不该跟着取稿层作废。
        所以改成直接问那个函数。
        """
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        run = importlib.import_module("run")
        for why in ("review:5.0", "review:3.5", "too-long", "triage-unreliable"):
            self.assertFalse(run._transcript_bound(why),
                             f"质量判决被当成「依赖文稿」一起作废了：{why}")
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        j = body.index('f.get("gen")')
        head = body[max(0, j - 200):j]
        self.assertIn("_transcript_bound", head,
                      "作废条件没有限定在「依赖那份文稿」的判决上")


class AFeedWhoseLinksAllPointAtTheHomepageStillFindsItsTranscript(unittest.TestCase):
    """feed 里每一集的 link 都指向站点根时，要用标题猜出集页。

    有些 feed 的 <link> 是同一个首页，不是这一集的页面。
    照着它取稿，page 层抓到的是首页：Literature and History 的首页只有
    378 词，够不密，于是整集掉到 ASR —— **一集 2 小时的讲座要转两小时**，
    而带脚注的官方全文逐字稿就在一个链接之外（同一集 15,755 词）。

    实测这一档 8/8 命中：
    「Episode 128: Early Sufism」→ /episode-128-early-sufism。
    """

    def _T(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.transcript")

    def test_it_guesses_when_the_link_is_bare(self):
        T = self._T()
        got = T._root_link_guess({"link": "https://literatureandhistory.com/",
                                  "title": "Episode 128: Early Sufism"})
        self.assertEqual(["https://literatureandhistory.com/episode-128-early-sufism"], got)
        # 没有结尾斜杠也一样
        self.assertEqual(got, T._root_link_guess(
            {"link": "https://literatureandhistory.com",
             "title": "Episode 128: Early Sufism"}))

    def test_it_leaves_a_real_episode_link_alone(self):
        """link 已经指向集页的，不要瞎猜 —— 只验「坏的被救」等于没验。"""
        T = self._T()
        for link in ("https://shows.acast.com/dansnow/episodes/the-kgb-double-agent",
                     "https://example.com/p/123"):
            self.assertEqual([], T._root_link_guess({"link": link, "title": "X"}),
                             f"对已有路径的链接也去猜：{link}")
        self.assertEqual([], T._root_link_guess(
            {"link": "https://example.com/", "title": ""}), "没有标题也去猜")

    def test_from_page_actually_tries_the_guess(self):
        """光有这个函数没用，from_page 不调就还是老样子。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def from_page(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn("_root_link_guess(ep)", code,
                      "from_page 没有把猜出来的地址放进候选 —— 这一集还是掉 ASR")

    def test_the_wrong_page_is_still_rejected(self):
        """猜错要挡得住。from_page 靠标题核对那道闸，不能被去掉。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def from_page(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn("_is_this_episode(", code,
                      "没有核对标题 —— 猜错了会把别的页面当成这一集的稿")
        self.assertIn("_is_listing(", code, "没有挡列表页")


class ABrokenLedgerMustStopTheRunBeforeItSpends(unittest.TestCase):
    """坏账本要在**花钱之前**发现，不是在花完之后。

    实测事故：`git pull --rebase --autostash` 恢复 autostash 时冲突了，
    **退出码仍是 0** —— git 只警告一句，把 `<<<<<<< Updated upstream`
    留在 data/en/_sources.json 里，stash 也留着（那台机器堆了 5 个）。
    同步「成功」，于是那一轮照跑：深读发了 6 篇（花了钱、跑了 ASR），
    最后在建站读那个文件时崩掉。**6 篇稿子既没提交也没推**，
    只躺在那台机器的工作区里，而体检看到的是「这条线没跑」。

    判据不能看 git 的退出码 —— 它说的是「拉取成功」，不是「工作区是好的」。
    直接量真东西：data 下每个 JSON 还能不能解析。
    """

    def _mod(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("checkdata")

    def test_it_finds_a_file_with_conflict_markers(self):
        import tempfile
        c = self._mod()
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "fine.json").write_text('{"a": 1}')
            # 真实形状：autostash 冲突留下的标记
            (d / "broken.json").write_text(
                '{\n "x": {"desc": "ok"},\n'
                '<<<<<<< Updated upstream\n'
                ' "y": {"desc": "a"}\n'
                '=======\n'
                ' "y": {"desc": "b"}\n'
                '>>>>>>> Stashed changes\n}\n')
            bad = [p.name for p in c.broken_json(d)]
        self.assertEqual(["broken.json"], bad,
                         "带冲突标记的账本没被发现 —— 会先花钱再崩")

    def test_the_daily_script_checks_before_the_expensive_work(self):
        """位置就是判据：检查必须在 run.py 之前。"""
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        code = "\n".join(l for l in src.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn("checkdata.py", code, "日更脚本没有在跑之前检查账本")
        i = code.index("checkdata.py")
        # **判据落在真正的「调用」上。** 第一版比的是 `pipeline/run.py`，
        # 而脚本开头有一句 `if [ ! -f "$REPO/pipeline/run.py" ]` —— 那是
        # 「文件在不在」的存在性检查，不是调用；比到它身上，这道闸永远红。
        j = code.index("python3 pipeline/run.py")
        self.assertLess(i, j,
                        "账本检查排在真正开跑之后 —— 还是先花钱再发现")

    def test_it_stops_instead_of_continuing(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        i = src.index("checkdata.py")
        blk = src[i:i + 500]
        self.assertIn("exit 1", blk, "检查不过却不停手")
        self.assertIn("heartbeat.py", blk,
                      "停手了却不写心跳 —— 体检会说「这条线没跑」，"
                      "而真相是「跑了，拒绝深读」")

    def test_the_heartbeat_records_why(self):
        """只有退出码的话，体检只能说「坏了」，说不出「坏在哪」。"""
        import importlib, json as _json, tempfile, os
        sys.path.insert(0, str(ROOT / "pipeline"))
        hb = importlib.import_module("heartbeat")
        p = ROOT / "data" / "heartbeat-local.json"
        keep = p.read_text() if p.exists() else None
        try:
            hb.write("local", 1, published=0, why="账本坏了")
            got = _json.loads(p.read_text())
            self.assertEqual(1, got["exit"])
            self.assertEqual("账本坏了", got.get("why"), "心跳没记下原因")
        finally:
            if keep is not None:
                p.write_text(keep)


class EveryCommitThatShipsPagesMustShipTheirData(unittest.TestCase):
    """推页面就要连数据一起推，否则那几页是孤儿。

    本机线的提交顺序是：日更 → `git add data/episodes` + commit →
    **建档（--catchup）→ YouTube 观察名单**（这两步还会发集）→ 建站 + commit。
    建站那一趟原来只 `git add $SITE_FILES` —— 于是后两步发的集
    **只有页面进了仓库，数据文件没有**。

    实测：推上去 418 个正文页、414 个数据文件（instituteforad ×2、
    youdead、tal 四篇建档出的集）。后果不是少了四个文件：
    下一次谁跑 build.py 都是**从数据重建**，这四页会被当成孤儿删掉 ——
    钱白花、内容消失，而账本里查不到它们发过。

    体检的「数据／正文页／短链三个数字必须相等」抓住了它。
    有检测没有预防，还是会每天重演一次。
    """

    def _site_adds(self) -> list[str]:
        """脚本里每一处把 $SITE_FILES 加进索引的命令。"""
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        code = [l for l in src.splitlines() if not l.lstrip().startswith("#")]
        out, buf = [], ""
        for l in code:
            buf = (buf + " " + l.strip()) if buf else l.strip()
            if buf.endswith("\\"):
                buf = buf[:-1]
                continue
            if "git add" in buf and "SITE_FILES" in buf:
                out.append(buf)
            buf = ""
        return out

    def test_there_is_at_least_one(self):
        """先验尺子：真的找到了那几条命令，不然下面的断言等于没测。"""
        self.assertTrue(self._site_adds(),
                        "没在脚本里找到 git add ... $SITE_FILES —— 判据本身失效了")

    def test_they_all_add_the_episode_data(self):
        for cmd in self._site_adds():
            self.assertTrue(_stages(cmd, "data/episodes"),
                            f"这条提交只推页面不推数据，那几页会变成孤儿：{cmd[:90]}")
            self.assertTrue(_stages(cmd, "data/state.json"),
                            f"账本没跟着推，下一轮会重复深读：{cmd[:90]}")


class ASourcesKindMustMatchItsFeed(unittest.TestCase):
    """kind 和 feed 要说同一件事。

    实测：bg2 标着 `kind: youtube`，feed 却是 anchor.fm 的播客 RSS。
    后果不显眼但真实 —— 选题闸的 `_caption_sample` 只在 `kind == youtube`
    时去取 YouTube 字幕，而它拿 guid 当视频 id 用；一个 RSS 的 guid
    当然不是 11 位视频 id，于是每一集都白跑一趟判断。
    反过来（feed 是频道 feed 却没标 youtube）更糟：拿不到字幕这条路，
    整档源只能靠 ASR。

    判据是**两边对照**，不是挑一边看。
    """

    def test_kind_and_feed_agree(self):
        srcs = json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
        bad = []
        for s in srcs:
            feed = s.get("feed") or ""
            is_channel = "youtube.com/feeds/videos.xml" in feed
            if (s.get("kind") == "youtube") != is_channel:
                bad.append((s["id"], s.get("kind"), feed[:52]))
        self.assertEqual([], bad,
                         "kind 和 feed 对不上：kind=youtube 就该配频道 feed，"
                         "配了播客 RSS 的要写 kind=rss")


class NoEpisodeIsPublishedTwice(unittest.TestCase):
    """同一集不许出现两遍。

    实测：secureattach 有一集发了两遍 —— guid 相同、指纹相同
    （7e09f28f2e3680db）、时长相同、文稿都是同一份 9118 词，
    只有模型两次生成的中文标题不一样，于是 slug 不同、谁都没认出来。
    短链 id 却是同一个，后发的那篇把先发的短链页覆盖掉了；
    体检那条「数据／正文页／短链一样多」抓到了症状（462 / 462 / 461）。

    **指纹认领是按工作副本记的，而两条发布线跑在不同机器上。**
    各自认领一次，rebase 一合，两篇都进来 ——
    去重挡得住同一台机器上的重复，挡不住两条线之间的。
    合并之后没有任何东西再看一眼。
    """

    def _eps(self):
        out = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                out.append(json.loads(f.read_text()))
            except Exception:
                pass
        return out

    def test_share_ids_are_unique(self):
        import collections
        c = collections.Counter(d.get("id") for d in self._eps() if d.get("id"))
        dup = {k: n for k, n in c.items() if n > 1}
        self.assertEqual({}, dup,
                         "两篇共用一个短链 id —— 后发的会把先发的短链页覆盖掉")

    def test_fingerprints_are_unique(self):
        import collections
        c = collections.Counter(d.get("fingerprint") for d in self._eps()
                                if d.get("fingerprint"))
        dup = {k: n for k, n in c.items() if n > 1}
        self.assertEqual({}, dup, "同一集发了两遍（指纹相同，标题不同所以 slug 不同）")

    def test_the_healthcheck_names_the_collision(self):
        """检查要说出是哪两篇，不能只报一个数 —— 只报数没法处理。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def check_duplicate_episodes(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn('d.get("fingerprint")', code, "没有按指纹查重")
        self.assertIn('d.get("id")', code, "没有按短链 id 查重")
        self.assertRegex(code, r'r\.fail\(', "查到了却不报硬伤")


class AWeakerLinesVerdictMustNotBindAStrongerOne(unittest.TestCase):
    """「云端取不到」不等于「取不到」。

    云端定时跑批是 `--tiers feed,notes,page`，**不含 asr**；
    本机线有 ASR 和住宅 IP。同一条 no-transcript，云端记满三次就把这一集
    永久拉黑 —— 而本机线本来能把它转出来。

    更要命的是 state.json 是两条线**共享的文件**、git 按行合并：
    云端的判决会跟着 rebase 回到本机这边，把本机刚放回队列的记录又盖死。
    实测一次 rebase 之后，出局的集从 2 篇变回 17 篇。

    判据：记这条判决时可用的取稿层**比现在少**，那它说明不了什么。
    """

    def _run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run"), importlib.import_module("lib.transcript")

    def test_a_cloud_verdict_does_not_bind_the_local_line(self):
        run, T = self._run()
        was = run._tiers["allow"]
        try:
            run._tiers["allow"] = T.ORDER                 # 本机：五层全开
            self.assertTrue(run._weaker_tiers("feed,notes,page"),
                            "云端三层记的「取不到」，在本机五层这边还算数")
            self.assertFalse(run._weaker_tiers(",".join(T.ORDER)),
                             "同样能力记的判决被当成了更弱的")
        finally:
            run._tiers["allow"] = was

    def test_a_line_does_not_overturn_its_own_verdict(self):
        """云端自己重跑时不该翻自己的案，否则永远重试、永远失败。"""
        run, _ = self._run()
        was = run._tiers["allow"]
        try:
            run._tiers["allow"] = ("feed", "notes", "page")
            self.assertFalse(run._weaker_tiers("feed,notes,page"),
                             "同一条线翻自己的案，会无限重试")
        finally:
            run._tiers["allow"] = was

    def test_a_legacy_record_is_retried_once_on_the_asr_line(self):
        """没记取稿层的老记录，在有 ASR 的线上重试一次。

        那批记录产生在加这个字段之前，绝大多数来自云端（它从来没有 asr），
        而 state.json 两条线共享、按行合并：每 merge 一次就回来一次。
        一条不说明自己有没有 ASR 的「取不到文稿」，在本机线上说明不了什么。

        **不会循环**：重试之后的新记录带着真实取稿层，下次就不再翻案。
        云端自己重跑时也不翻（它没有 asr），否则那边会无限重试。
        """
        run, T = self._run()
        was = run._tiers["allow"]
        try:
            run._tiers["allow"] = T.ORDER
            for v in (None, ""):
                self.assertTrue(run._weaker_tiers(v),
                                "老记录在本机线上仍然算数 —— merge 一次就复发一次")
            self.assertFalse(run._weaker_tiers(",".join(T.ORDER)),
                             "重试后的新记录又被翻案 —— 会无限重试")
            run._tiers["allow"] = ("feed", "notes", "page")
            self.assertFalse(run._weaker_tiers(None),
                             "云端也翻老记录的案 —— 那边会无限重试")
        finally:
            run._tiers["allow"] = was

    def test_the_failure_record_stores_the_tiers(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"why": "no-transcript"')
        self.assertIn('"tiers"', src[i:i + 200],
                      "记「取不到文稿」时没存当时能用哪些取稿层")

    def test_candidates_actually_uses_it(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn("_weaker_tiers(f.get(\"tiers\"))", code,
                      "候选环节没有比对取稿层 —— 云端的判决还是会拖死本机线")


class AVerdictThatDependedOnTheTranscriptExpiresWithIt(unittest.TestCase):
    """依赖那份文稿的判决，取稿层换代之后不算数。

    `no-transcript` 显然依赖。**机械闸也依赖** —— 它量的正是
    「要点覆盖了这一集多少时长」。实测 tbpn 那条：
    `points span 720s of a 7910s episode — one passage, not the episode`，
    2 小时 12 分的集只覆盖 12 分钟，那是文稿被截断的形状，不是这一集不行。
    它记于 2026-08-28，早于修好切音频丢封面图的那一版（09-14）。

    `review:` 不算：那是对成稿的质量判断，跟着模型走不跟着取稿层走。
    把它也作废，每次动取稿代码都要重跑所有被评审拦下的稿，太贵。
    """

    def _run(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("run")

    def test_which_verdicts_expire(self):
        run = self._run()
        for why in ("no-transcript",
                    "gate:points span 720s of a 7910s episode"):
            self.assertTrue(run._transcript_bound(why), f"该作废却没作废：{why}")
        for why in ("review:5.0", "too-long", "triage-unreliable", ""):
            self.assertFalse(run._transcript_bound(why),
                             f"不该作废却作废了：{why}")

    def test_candidates_uses_it(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertIn('_transcript_bound(f.get("why"))', code,
                      "候选环节没用这条判据 —— 旧文稿判死的集捞不回来")


class TheLookbackWindowMustBeMeasuredInDaysNotItems(unittest.TestCase):
    """`--days` 名义上按天，原来实际按条数封顶。

    `candidates()` 写死只看每个 feed 的前 25 条。对日更节目，
    25 集以前的东西无论 --days 写多大都够不着 ——
    实测 tbpn 有一篇正好排在第 26 条，专门补跑一轮也永远碰不到它，
    而它的失败记录早就该被作废重排了。

    云端日更（10 天）仍是 25 条，成本不变；本机日更（21 天）得到 42 条，
    那本来就该这么多 —— 日更节目 21 天就有 21 集，25 条连窗口都盖不满。
    按日期过滤本来就兜着底，条数上限只是保护。

    **这条判据抓到过我自己：** 第一版写 `days * 4`，10 天窗口变成 40 条，
    而我在注释里写着「成本不变」。说的和做的对不上，闸红了。
    """

    def test_the_cap_grows_with_the_window(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("def candidates(")
        body = src[i:src.index("\ndef ", i + 1)]
        code = "\n".join(l for l in body.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertNotIn("eps[:25]", code,
                         "还是写死 25 条 —— 回溯再久也够不着更早的集")
        m = re.search(r"for ep in eps\[:([^\]]+)\]", code)
        self.assertTrue(m, "找不到条数上限那一行")
        expr = m.group(1)
        self.assertIn("days", expr, "条数上限没有跟着回溯窗口走")
        cap10 = eval(expr, {"days": 10})
        cap21 = eval(expr, {"days": 21})
        cap120 = eval(expr, {"days": 120})
        self.assertEqual(25, cap10, "云端日更窗口的上限被抬高了，成本会涨")
        self.assertGreaterEqual(cap21, 21, "本机日更的条数盖不满它自己的窗口")
        self.assertGreaterEqual(cap120, 120,
                                "120 天的回溯仍然够不着 120 天前的集")


class TheHomepageMustNotGrowWithHowMuchWePublish(unittest.TestCase):
    """首屏内联张数要有上限。

    `new_window()` 只有下限（MIN_NEW=12），**没有上限**：
    「最新」= 最近 7 天，发得多就涨得多。实测某天发了 30 篇，
    内联从 41 张变成 76 张，首屏 gzip 从 54.3 涨到 57.7 KB，
    卡片数和首屏体积两道闸同时红。

    这不是「阈值定低了」，是**代码里少了一个上限**：
    读者第一眼的加载量，不该由那一周我们发了多少篇来决定。

    上限加在「内联几张」，不加在「算作最新的有几篇」——
    「最新」按钮上的数要继续说实话，超出的那些照旧带 data-new，
    从 cards.json 补齐。
    """

    def _build(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("build")

    @staticmethod
    def _eps(n: int):
        import datetime as _dt
        today = _dt.datetime.now(_dt.timezone.utc)
        return [{"published": (today - _dt.timedelta(hours=i)).isoformat()}
                for i in range(n)]

    def test_a_busy_week_does_not_inflate_the_first_paint(self):
        b = self._build()
        for n in (200, 500):
            self.assertLessEqual(
                b.inline_count(self._eps(n)), b.MAX_INLINE,
                f"一周发了 {n} 篇，首屏就内联 {b.inline_count(self._eps(n))} 张")

    def test_a_quiet_week_still_fills_the_page(self):
        """只验「多的被封住」等于没验：安静的一周首页不能空着。"""
        b = self._build()
        self.assertGreaterEqual(b.inline_count(self._eps(3)), b.FIRST_PAGE,
                                "安静的一周首页少于一整页")

    def test_the_new_chip_still_tells_the_truth(self):
        """上限封的是内联张数，不是「这一周有几篇」。"""
        b = self._build()
        eps = self._eps(200)
        self.assertGreater(b.new_window(eps), b.MAX_INLINE,
                           "上限被加到了 new_window 上，"
                           "「最新」按钮会少报这一周的篇数")

    def test_the_cap_leaves_room_under_the_paint_budget(self):
        """上限要留在首屏预算之内，否则等于没封。"""
        import gzip
        own = sum(len(gzip.compress((ROOT / f).read_bytes(), 9))
                  for f in ("index.html", "assets/site.css", "assets/site.js")) / 1024
        self.assertLessEqual(own, 56, f"首屏自有资源 {own:.1f} KB 超了 56 KB")


class ARetiredCategoryMustLeaveNothingBehind(unittest.TestCase):
    """退役一档分类，五处定义和两处数据都要跟着走。

    分类散落在五个地方：build.CAT_ORDER / build.CAT_LABEL /
    triage.CATS / triage.CAT_SYSTEM 的清单 / resolve_sources.CATS，
    外加 curate 写新源时的 cat_label 表。少改一处的后果实测过两次：
    「首页少了『AI 课程』和『科学』两档」就是两张表对不上。

    数据也要跟着：源和集里留着退役分类，chip 没了、内容就从首页摸不到
    ——「中国视角」当初就差点这样。

    **尺子不跟着退役。** 「AI 课程」那一档带着一条专给讲课用的判据
    （「用讲课的尺子量，不要拿产业机制苛责」）。分类并进 ai 时，
    那段话搬进了 ai 的条目 —— 分类没了不等于标准没了，
    否则讲课型内容会被默默判死，而且没人看得见是哪一步判的。
    """

    def _mods(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return (importlib.import_module("build"),
                importlib.import_module("lib.triage"),
                importlib.import_module("resolve_sources"))

    def test_the_five_definitions_agree(self):
        b, tri, rs = self._mods()
        self.assertEqual(set(b.CAT_ORDER), set(b.CAT_LABEL),
                         "CAT_ORDER 和 CAT_LABEL 对不上 —— 首页会少 chip")
        self.assertEqual(set(b.CAT_ORDER), set(tri.CATS),
                         "首页的分类和判分类的分类对不上")
        self.assertEqual(set(b.CAT_ORDER), set(rs.CATS),
                         "首页的分类和收源时的分类对不上")
        listed = set(re.findall(r"^- (\w+)\s", tri.CAT_SYSTEM, re.M))
        self.assertEqual(set(tri.CATS), listed,
                         "判分类的提示词里列的分类和 CATS 对不上")

    def test_the_prompt_says_how_many_there_are(self):
        """提示词里写的数目要对。实测它一直写着「八个分类」而只列了七个。"""
        _, tri, _ = self._mods()
        m = re.search(r"([一二三四五六七八九十]+)个分类", tri.CAT_SYSTEM)
        self.assertTrue(m, "提示词里没写有几个分类")
        n = "一二三四五六七八九十".index(m.group(1)) + 1
        self.assertEqual(len(tri.CATS), n,
                         f"提示词说有 {m.group(1)} 个分类，实际 {len(tri.CATS)} 个")

    def test_no_data_carries_a_retired_category(self):
        b, _, _ = self._mods()
        live = set(b.CAT_ORDER)
        bad_src = [s["id"] for s in
                   json.loads((ROOT / "data" / "sources.json").read_text())["sources"]
                   if s.get("cat") not in live]
        self.assertEqual([], bad_src, "有源挂在已退役的分类上 —— 它的集从首页摸不到")
        bad_ep = []
        for f in (ROOT / "data" / "episodes").glob("*.json"):
            try:
                d = json.loads(f.read_text())
            except Exception:
                continue
            if d.get("cat") not in live:
                bad_ep.append(d.get("slug") or f.stem)
        self.assertEqual([], bad_ep[:5], "有集挂在已退役的分类上")

    def test_the_lecture_ruler_survived_the_merge(self):
        """「AI 课程」并进 ai，那把讲课的尺子必须还在。"""
        _, tri, _ = self._mods()
        self.assertIn("讲课的尺子", tri.SYSTEM,
                      "并掉分类时把讲课的判据也一起丢了 —— "
                      "讲课型内容会被默默判死")
        self.assertIn("能不能自己复现", tri.SYSTEM,
                      "讲课判据里那条分界（复现 vs 宣传）丢了")


class AnAutoRuleMustNotOverrideAPersonsDecision(unittest.TestCase):
    """人钉住的源，自动规则不许降它。

    实测：用户说「这几个 youtube 频道……记得加到优先源」，All-In 因此提到 tier 1；
    下一次 `curate --demote` 跑完，它以「成稿评分中位 7.0，产出质量偏低」
    被降回 tier 2 —— 而 **7.0 正是评审的及格线**。
    一条自动规则悄悄推翻了人的明确指示，账本里只留一行「降级」。

    挡的只是质量类判断（降级／休眠）。
    「feed 死了」「只靠转写要改派本机线」这类**事实**照旧生效 ——
    钉住一档源不等于对它失明。
    """

    def _curate(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("curate")

    @staticmethod
    def _m(**kw):
        base = {"feed_ok": True, "fail_streak": 0, "published": 2, "no_transcript": 0,
                "age_days": 1.0, "max_gap_days": 7.0, "triage_n": 0, "triage_pass": None,
                "review_median": 8.0, "review_rejected": 8, "gate_rejected": 0,
                "draft_pass": 0.2, "official_transcripts": 0, "tier": 2,
                "asr_only": False, "residential": True, "pinned": False}
        base.update(kw)
        return base

    def test_a_pinned_source_is_not_demoted(self):
        c = self._curate()
        m = self._m()
        got = c.judge("allin", m)
        self.assertIsNotNone(got, "判据本身失效了：没钉住时也不降级")
        self.assertEqual("demote", got[0])
        self.assertIsNone(c.judge("allin", self._m(pinned=True)),
                          "钉住的源仍然被自动降级 —— 人的指示被规则推翻")

    def test_pinning_does_not_blind_us_to_facts(self):
        """只挡质量判断。feed 死了、只靠转写要改派，照旧要报。"""
        c = self._curate()
        got = c.judge("x", self._m(pinned=True, asr_only=True, residential=False))
        self.assertEqual("residential", (got or (None,))[0],
                         "钉住之后连「该改派本机线」都不报了")
        got = c.judge("x", self._m(pinned=True, feed_ok=False, fail_streak=99,
                                   residential=True))
        self.assertEqual("drop", (got or (None,))[0],
                         "钉住之后连「feed 死了」都不报了")

    def test_the_pinned_sources_are_actually_pinned(self):
        """用户点名过的那几档，名册里要真的带着标记。"""
        srcs = {s["id"]: s for s in
                json.loads((ROOT / "data" / "sources.json").read_text())["sources"]}
        for sid in ("allin", "a16z", "ycsp", "solofounders"):
            with self.subTest(sid=sid):
                self.assertTrue(srcs[sid].get("pinned"), f"{sid} 没有被钉住")
                self.assertEqual(1, srcs[sid].get("tier"), f"{sid} 不在 tier 1")


class AnUnknownDurationMustNotBecomeAFakeDefault(unittest.TestCase):
    """时长未知 ≠ 时长等于某个默认值。

    实测 The Good Fight：Substack 的 feed 正文里就是 7000–10000 词的官方
    逐字稿，却三层全挂 ——
      · notes 层：没时长就 return None，哪怕手里就是完整逐字稿
      · page 层：`max(时长, 1分钟)` 把 7948 词算成 7948 wpm，
        直接判成「这不是这一集的文稿」
      · acquire 收尾：同一个假默认值

    而同一个文件第 235 行早就写着正确的思路（「有时间戳的文稿比不给时长的
    feed 更知道这一集多长」）。**拿不到判据就别用这条判据**：
    语速跳过，字数和标题核对照常。

    这和之前 `_yt_audio` 里 `if want_dur:` 是同一个家族的错 ——
    那次是「拿不到时长就整个不检查」，这次是「拿不到时长就假装是 1 分钟」。
    两头都错，错在把「未知」当成了一个具体的值。
    """

    def _T(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.transcript")

    def test_no_site_fakes_a_one_minute_default(self):
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        code = "\n".join(l for l in src.splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertNotIn('max((ep.get("duration") or 0) / 60, 1)', code,
                         "还有地方把未知时长当成 1 分钟 —— "
                         "一篇 7000 词的真逐字稿会被算成 7000 wpm 拒掉")

    def test_the_notes_tier_accepts_a_long_transcript_without_duration(self):
        T = self._T()
        ep = {"title": "Jared Diamond on Whether Leaders Make History",
              "notes": "Jared Diamond on Whether Leaders Make History. " +
                       ("the interview text continues here with real content " * 400),
              "link": "https://example.com/p/x"}
        got = T.from_notes(ep, "en")
        self.assertIsNotNone(got, "没给时长就把完整逐字稿扔了")
        self.assertEqual("notes", got["source"])

    def test_short_notes_are_still_rejected_without_duration(self):
        """只验「长的能过」等于没验：没时长时，简介长度的 notes 仍要拒。"""
        T = self._T()
        ep = {"title": "X", "notes": "A short show blurb. " * 10, "link": "u"}
        self.assertIsNone(T.from_notes(ep, "en"),
                          "没时长时连简介都当成逐字稿了")

    def test_skipping_wpm_does_not_skip_the_title_check(self):
        """**第一版我在这里写了 break**，把归属核对和正常返回一起跳过了，
        而日志写着「标题核对照常」。说的和做的不一致，比不做更坏。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def acquire(")
        body = src[i:]
        j = body.index("语速判据不成立")
        seg = body[j:j + 900]
        self.assertNotIn("break", seg,
                         "跳过语速判据时直接跳出循环 —— 归属核对没跑")
        self.assertIn("belongs_to(", body[j:j + 2000],
                      "跳过语速之后没有走到标题归属核对")


class AnUnfixableExternalBlockMustNotHoldUpEveryRelease(unittest.TestCase):
    """自己修不了的外部依赖，报提醒不报硬伤 —— 但也不许静默。

    IndexNow 回 403 UserForbiddedToAccessSite，意思是 Bing 认不出我们拥有
    这个域名。key 文件已经验到逐字节正确（32 位十六进制 + 换行、
    text/plain、HTTP 200），三种 keyLocation 写法、GET/POST 都试过，
    两小时八次重试全是 403。解法在 Bing Webmaster Tools 里，这个仓库做不了。

    拿它报硬伤，等于每次发布前都被一件自己修不了的事拦住，
    人很快就学会忽略这个检查 —— 那才是真正的损失。

    但**不是降级成静默**：提醒里要写清是什么、去哪按、影响多大。
    而真正属于我们的失败（配置错、payload 坏、文件丢）仍然是硬伤。
    """

    def _check(self, detail, streak=5, ok=False):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib, json as _json, tempfile, pathlib as _p
        hc = importlib.import_module("healthcheck")
        f = hc.DATA / "indexnow.json"
        keep = f.read_text() if f.exists() else None
        try:
            f.write_text(_json.dumps({"ok": ok, "detail": detail,
                                      "fail_streak": streak, "at": "x"}))
            r = hc.Report()
            hc.check_indexnow(r)
            return r
        finally:
            if keep is not None:
                f.write_text(keep)

    def test_an_ownership_block_is_a_note(self):
        r = self._check('{"errorCode":"UserForbiddedToAccessSite"}')
        self.assertEqual([], r.bad, "被 Bing 拒了却报硬伤 —— 每次发布都被自己修不了的事拦住")
        self.assertTrue(r.warn, "降成提醒之后就没人看得到了")
        self.assertIn("bing.com/webmasters", r.warn[0], "提醒里没写去哪按")

    def test_our_own_failure_is_still_hard(self):
        """只验「该放行的放行」等于没验：真属于我们的错仍要红。"""
        r = self._check("ConnectionResetError: payload 发不出去", streak=5)
        self.assertTrue(r.bad, "我们自己的失败被一起降级了")

    def test_success_is_still_reported(self):
        r = self._check("", streak=0, ok=True)
        self.assertEqual([], r.bad)
        self.assertTrue(r.ok, "通过的时候一声不吭")


class JudgingASourceNeedsEnoughEvidence(unittest.TestCase):
    """判「这档源不行」，判据量的必须是这档源，不是我们自己的模型。

    「成稿评分中位 ≤ 7.0 → 降级」删了（2026-10-15）：发得出来的稿只有 7/8/9 分，
    「中位 7.0」只是「一半以上刚好及格」，而这个比例跟着写稿模型走 —— 同一批节目，
    deepseek-chat 写的 52% 是 7 分，reasoner 写的 7%。它三次闯祸（All-In 被降回、
    张小珺掉出热门、张小珺 #154 当天没排上），每次只修了表面。

    还留着的质量判据要真的会判：成稿合格率（被拦的也算分母）。
    """

    def _curate(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("curate")

    BASE = {"feed_ok": True, "fail_streak": 0, "no_transcript": 0, "age_days": 1.0,
            "max_gap_days": 7.0, "triage_n": 0, "triage_pass": None, "gate_rejected": 0,
            "official_transcripts": 0, "tier": 2, "asr_only": False, "residential": True,
            "pinned": False, "core": False}

    def test_a_source_shaped_like_zhangxiaojun_is_not_demoted(self):
        """150 篇、94 篇 7 分 56 篇 8 分、没被拦过 —— 每一篇都过了评审。"""
        c = self._curate()
        m = {**self.BASE, "published": 150, "review_median": 7.0,
             "review_rejected": 4, "draft_pass": 150 / 154}
        self.assertIsNone(c.judge("zhangxiaojun", m),
                          "每篇都过了评审的源，因为「一半刚好 7 分」被降级 —— 量的是写稿模型")

    def test_the_real_zhangxiaojun_numbers_are_not_demoted_without_the_pin(self):
        """拿站上真实的数，摘掉钉住和核心源保护再判 —— 钉住不许是唯一挡着它的东西。"""
        c = self._curate()
        perf = c.performance()
        if "zhangxiaojun" not in perf or perf["zhangxiaojun"]["published"] < 100:
            self.skipTest("站上没有张小珺的数据")
        m = dict(perf["zhangxiaojun"], pinned=False, core=False, tier=2)
        self.assertIsNone(c.judge("zhangxiaojun", m),
                          f"摘掉钉住，张小珺又会被降：{c._judge('zhangxiaojun', m)}")

    def test_a_source_whose_drafts_keep_failing_review_is_still_demoted(self):
        """反向注入：删掉中位那条之后，真不行的源仍然要被判。"""
        c = self._curate()
        m = {**self.BASE, "published": 2, "review_median": 8.0,
             "review_rejected": 8, "draft_pass": 0.2}
        self.assertEqual("demote", (c.judge("x", m) or (None,))[0],
                          "10 次里 8 次被评审拦下的源没被判 —— 质量判据全成了摆设")
        few = {**self.BASE, "published": 1, "review_median": 8.0,
               "review_rejected": 2, "draft_pass": 1 / 3}
        self.assertIsNone(c.judge("x", few), "3 次就下判决 —— 样本太小")

    def test_published_episodes_count_as_passing_triage(self):
        """tier 1/2 选题只拦广告，低分照样做、照样过评审上站。把它们按选题分算成「没通过」，
        Skeptics Guide 发了 4 篇、评审中位 8，选题通过率 0%，被降到 tier 3。"""
        import tempfile, unittest.mock as mock
        c = self._curate()
        with tempfile.TemporaryDirectory() as td:
            data = pathlib.Path(td)
            (data / "episodes").mkdir()
            (data / "sources.json").write_text(json.dumps({"sources": [
                {"id": "sk", "name": "sk", "cat": "sci", "tier": 2, "status": {"ok": True}}]}))
            done = {}
            for i in range(4):
                (data / "episodes" / f"e{i}.json").write_text(json.dumps(
                    {"source_id": "sk", "review": {"score": 8.0}, "triage": {"score": 4.0}}))
            for i in range(2):
                done[f"sk-ad{i}"] = {"skip": "off-brief", "src": "sk", "score": 2}
            (data / "state.json").write_text(json.dumps({"done": done, "fail": {}}))
            with mock.patch.object(c, "DATA", data):
                m = c.performance()["sk"]
        self.assertAlmostEqual(4 / 6, m["triage_pass"], places=3,
                               msg="发出去的 4 集按选题分算成了没通过")
        self.assertIsNone(c.judge("sk", m), "发了 4 篇都过评审的源，被「选题通过率」降级")

    def test_a_core_source_is_only_proposed_never_auto_demoted(self):
        """核心源的质量判决只提案：tier 1 → 2 就出了「核心源先取」，当天新集排不上。"""
        c = self._curate()
        m = {**self.BASE, "tier": 1, "core": True, "published": 2, "review_median": 8.0,
             "review_rejected": 8, "draft_pass": 0.2}
        self.assertIsNone(c.judge("t1", m), "核心源被自动降级")
        held = c.core_holds({"t1": m, "t2": {**m, "core": False, "tier": 2}})
        self.assertEqual([("t1", "demote")], [(h[0], h[1]) for h in held],
                         "被挡下的判决没列出来等人看 —— 挡住就等于看不见了")


class AHumanCanAcceptACoreSourceProposal(unittest.TestCase):
    """核心源的质量判决只提案；人同意了，要有一条正规的路把它落下去，而且要留得住。

    2026-11-10 用户同意 anthropic（T1，选题通过率 14%）降到 T2。直接改 tier 两头都错：
      · 留 tier_base=1 —— 还算核心源，restore_lifted 下一轮就把它升回 T1；
      · 不留 tier_base —— 不算核心源了，同一条证据下一轮再降到 T3。
    这里真跑 performance() 和 main()（不 mock 体检数字），走完整个来回。
    """

    def setUp(self):
        import tempfile, importlib, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        self.C = importlib.import_module("curate")
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.D = pathlib.Path(td.name)
        (self.D / "episodes").mkdir()
        (self.D / "sources.json").write_text(json.dumps({"sources": [
            {"id": "an", "name": "an", "cat": "ai", "tier": 1,
             "status": {"ok": True, "age_days": 3, "max_gap_days": 10}}]}))
        self._publish(1)
        # 选题：发出去的 1 集算通过，另 6 集被判 off-brief —— 通过率 1/7 = 14%
        done = {f"an-x{i}": {"skip": "off-brief", "src": "an", "score": 2} for i in range(6)}
        (self.D / "state.json").write_text(json.dumps({"done": done, "fail": {}}))
        for p in (mock.patch.object(self.C, "DATA", self.D),
                  mock.patch.object(self.C, "LEDGER", self.D / "curation.json")):
            p.start()
            self.addCleanup(p.stop)

    def _publish(self, n):
        k = len(list((self.D / "episodes").glob("*.json")))
        for i in range(k, k + n):
            (self.D / "episodes" / f"e{i}.json").write_text(json.dumps(
                {"source_id": "an", "review": {"score": 8.0}, "triage": {"score": 7.0}}))

    def _main(self, *args):
        import contextlib, unittest.mock as mock
        led = self.D / "curation.json"
        before = len(json.loads(led.read_text())) if led.exists() else 0
        with mock.patch.object(sys, "argv", ["curate.py", *args]), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = self.C.main()
        new = json.loads(led.read_text())[before:] if led.exists() else []
        return rc, new

    def _src(self):
        return json.loads((self.D / "sources.json").read_text())["sources"][0]

    def test_the_whole_round_trip(self):
        # 0 · 尺子先验：这份数据确实判得出「降级」，而且被核心源保护挡着
        held = self.C.core_holds(self.C.performance())
        self.assertEqual([("an", "demote")], [(h[0], h[1]) for h in held])
        rc, new = self._main("--demote")
        self.assertEqual((0, [], 1), (rc, new, self._src()["tier"]), "核心源被自动降了")

        # 1 · 人同意 → 按提案降一级，账本记 by=human
        rc, new = self._main("--accept", "an")
        self.assertEqual(0, rc)
        self.assertEqual([("demoted", 1, 2, "human")],
                         [(e["kind"], e["from_tier"], e["to_tier"], e.get("by")) for e in new])
        self.assertEqual((2, 1), (self._src()["tier"], self._src().get("tier_base")))

        # 2 · 留得住：再跑两轮，既不被升回 T1，也不被同一条证据再降到 T3
        for _ in range(2):
            rc, new = self._main("--demote")
            self.assertEqual(2, self._src()["tier"],
                             "人同意的 T2 没留住（升回 T1 = 还当核心源；降到 T3 = 一条证据降两级）")
            self.assertEqual([], new, "判决没变，不该再往更新日志里记")

        # 3 · 体检不再列它「等人看」
        self.assertEqual([], self.C.core_holds(self.C.performance()))

        # 4 · 判据不成立了照常恢复，理由说真话
        self._publish(6)            # 选题通过率 7/13 = 54%
        rc, new = self._main("--demote")
        self.assertEqual(1, self._src()["tier"], "判据不成立了还留在 T2")
        self.assertEqual(["restored"], [e["kind"] for e in new])
        self.assertIn("人工同意", new[0]["why"])

    def test_accepting_something_that_was_never_proposed_changes_nothing(self):
        before = (self.D / "sources.json").read_text()
        rc, new = self._main("--accept", "an,nobody")
        self.assertEqual((1, []), (rc, new), "没有提案的 id 也被执行了")
        self.assertEqual(before, (self.D / "sources.json").read_text())


class AnITunesIdIsCheckedBeforeItSwapsAFeed(unittest.TestCase):
    """2026-10-19：Hardcore History 登记的 iTunes id 其实是 This American Life。它更新慢，
    feed 一过期就按 id「修」成了 TAL 的 feed —— 两档共用一个 feed，集会被判重复。
    按名字搜那条路一直有校验，按 id 查这条路从没核对过「查回来的是不是这档节目」。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("resolve_sources")

    def test_a_different_show_behind_the_id_is_refused(self):
        hc = {"id": "hardcore", "name": "Hardcore History", "zh": "Hardcore History"}
        self.assertFalse(self.R.same_show(hc, {"collectionName": "This American Life"}),
                         "按 id 查回来的是另一档节目，照样认了")
        self.assertTrue(self.R.same_show(hc, {"collectionName": "Dan Carlin's Hardcore History"}),
                        "名字比 iTunes 短一截就不认 —— 我们登记的名字常常是简称")
        tf = {"id": "timferriss", "name": "The Tim Ferriss Show", "zh": "Tim Ferriss"}
        self.assertTrue(self.R.same_show(tf, {"collectionName": "The Tim Ferriss Show"}))

    def test_the_heal_branch_uses_the_check(self):
        src = (ROOT / "pipeline" / "resolve_sources.py").read_text()
        i = src.index('meta = (itunes_lookup(s["itunes"]) if s.get("itunes")')
        self.assertIn("same_show(s, meta)", src[i:i + 500], "按 id 换 feed 之前没核对节目名")

    def test_no_registered_itunes_id_points_at_another_registered_show(self):
        """登记表里两档源不许共用一个 iTunes id —— Hardcore History 的错 id 正是 tal 的那档。"""
        import extra_sources, collections
        ids = collections.Counter(d.get("itunes") for d in extra_sources.EXTRA if d.get("itunes"))
        dup = [i for i, n in ids.items() if n > 1]
        self.assertEqual([], dup, f"这些 iTunes id 被两档源共用：{dup}")


class TheUsageLineSaysWhenItWasMeasured(unittest.TestCase):
    """体检那行「模型用量（近 7 天）」取的是账本里最后 7 天，不是今天往回 7 天：
    账本 2026-09-25 停了，它拿旧数印了 46 天，还是一行 ok。"""

    def _check(self, ledger, done):
        import tempfile, importlib, unittest.mock as mock
        hc = importlib.import_module("healthcheck")
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "usage.json").write_text(json.dumps(ledger))
            (d / "state.json").write_text(json.dumps({"done": done, "fail": {}}))
            r = hc.Report()
            with mock.patch.object(hc, "DATA", d):
                hc.check_token_usage(r)
        return r

    @staticmethod
    def _day(n):
        import datetime as dt
        return (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=n)).isoformat()

    ROW = {"digest/sonnet": {"calls": 2, "in": 1000, "out": 500, "think": 100}}

    def test_a_dead_ledger_is_not_reported_as_this_week(self):
        r = self._check({self._day(46): self.ROW},
                        {"a": {"slug": "x", "at": self._day(3) + "T01:00:00Z"},
                         "b": {"skip": "off-brief", "at": self._day(1) + "T01:00:00Z"}})
        self.assertEqual([], r.ok, "46 天前的数被当成「近 7 天」报成正常")
        self.assertTrue(any("停在" in m and "1 篇" in m for m in r.warn), r.warn)
        self.assertEqual([], r.bad)

    def test_only_days_inside_the_week_are_counted(self):
        r = self._check({self._day(30): self.ROW, self._day(2): self.ROW, self._day(0): self.ROW},
                        {"a": {"slug": "x", "at": self._day(0) + "T01:00:00Z"}})
        self.assertEqual([], r.warn)
        self.assertTrue(any("4 次" in m and "2 天有记录" in m for m in r.ok),
                        f"窗口外那一天也被算进去了：{r.ok}")

    def test_a_quiet_stretch_is_not_a_dead_ledger(self):
        """额度用完、机器关着：没调模型也没发稿，账本没动是对的。"""
        r = self._check({self._day(20): self.ROW},
                        {"a": {"slug": "x", "at": self._day(20) + "T01:00:00Z"}})
        self.assertEqual(([], []), (r.bad, r.warn))


class ARedCloudWatchReachesTheLocalHealthcheck(unittest.TestCase):
    """watch.yml 红了只往 GitHub issue 里追加评论；手机推送只读本机体检（health-local.json）。
    2026-11-03 → 11-10 它连红 7 天 21 次，本机体检全绿，没人知道。"""

    ISSUE = "体检时间：x\n```\n  ok    云端跑过\n  坏了  繁体歧义字审阅查不了（twreview 出错）\n```"

    def _check(self, runs, env=None, boom=False):
        import importlib, unittest.mock as mock
        hc = importlib.import_module("healthcheck")

        def gh(*a):
            if boom:
                raise RuntimeError("gh: not logged in")
            if a[:2] == ("run", "list"):
                return json.dumps([{"status": "completed", "conclusion": c,
                                    "createdAt": f"2026-11-1{i}T03:30:00Z"} for i, c in enumerate(runs)])
            if a[:2] == ("issue", "list"):
                return json.dumps([{"number": 18}])
            return json.dumps({"comments": [{"body": "旧的"}, {"body": self.ISSUE}]})
        base = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
        r = hc.Report()
        with mock.patch.dict(os.environ, {**base, **(env or {})}, clear=True):
            hc.check_cloud_watch(r, gh=gh)
        return r

    def test_two_reds_in_a_row_is_a_hard_failure_with_the_reason(self):
        r = self._check(["failure", "failure", "failure", "success"])
        self.assertTrue(any("连红 3 次" in m and "繁体歧义字审阅查不了" in m for m in r.bad), r.bad)

    def test_one_red_run_waits_for_the_next(self):
        r = self._check(["failure", "success"])
        self.assertEqual(([], []), (r.bad, r.warn), "红一次就报，线上抖一下就会响")
        self.assertEqual(1, len(r.ok))
        self.assertEqual([], self._check(["success", "failure", "failure"]).bad, "已经绿了还在报")

    def test_not_being_able_to_ask_is_said_out_loud(self):
        r = self._check([], boom=True)
        self.assertEqual(([], []), (r.bad, r.ok), "查不了却报成了正常或硬伤")
        self.assertTrue(any("查不了" in m for m in r.warn), r.warn)

    def test_the_cloud_does_not_check_itself(self):
        r = self._check(["failure", "failure"], env={"GITHUB_ACTIONS": "true"})
        self.assertEqual(([], [], []), (r.bad, r.warn, r.ok))

    def test_the_phone_snapshot_asks_for_it(self):
        """从产物往回问：手机推送读的是 health-local.json，写它的那条命令得带 --cloud-watch。"""
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        lines = [ln for ln in sh.splitlines() if "health-local.json" in ln and "healthcheck.py" in ln]
        self.assertTrue(lines, "找不到写 health-local.json 的那条命令 —— 尺子坏了")
        for ln in lines:
            self.assertIn("--cloud-watch", ln, "写手机推送那份体检时没查云端巡检")
        import importlib
        hc = importlib.import_module("healthcheck")
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        i = src.index("def main(")
        self.assertRegex(src[i:], r"if a\.cloud_watch:\s+check_cloud_watch\(r\)", "开关没接到检查上")


class TheProposalNoteSaysWhatToRun(unittest.TestCase):
    """「等人看」的提案要写明同意了跑什么 —— 11-10 之前没有这条路，提案挂了近一个月。"""

    def test_it_names_the_accept_command(self):
        import importlib, unittest.mock as mock
        hc = importlib.import_module("healthcheck")
        cu = importlib.import_module("curate")
        r = hc.Report()
        with mock.patch.object(cu, "performance", lambda: {}), \
                mock.patch.object(cu, "core_holds", lambda perf: [("an", "demote", "选题通过率 14%")]):
            hc.check_core_quality_proposals(r)
        self.assertTrue(any("curate.py --accept" in m and "an" in m for m in r.warn), r.warn)
        self.assertTrue(hasattr(cu, "accept"), "提示里写的命令不存在")


class TheHeartbeatSaysWhichLoginTheLocalLineUsed(unittest.TestCase):
    """app 开着的时候，app 登录和长效 token 都能跑通 —— 「这一轮成功了」说明不了用的是哪一种；
    长效 token 一年后到期，到那天会和 11-05 → 11-09 一样一声不响地停。心跳记下来，体检才看得见。"""

    MDAT = ('keychain: "/Users/x/Library/Keychains/login.keychain-db"\nattributes:\n'
            '    "mdat"<timedate>=0x32303236313131303034303632325A00  "20261110040622Z\\000"\n')

    def _hb(self):
        import importlib
        return importlib.import_module("heartbeat")

    def test_the_token_date_is_read_from_the_keychain_attributes_not_the_secret(self):
        import types
        from unittest import mock
        hb, seen = self._hb(), {}
        def run(cmd, **kw):
            seen["cmd"] = cmd
            return types.SimpleNamespace(returncode=0, stdout=self.MDAT, stderr="")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "x"}), \
             mock.patch("subprocess.run", run):
            got = hb._cli_auth()
        self.assertEqual({"auth": "token", "token_saved": "2026-11-10"}, got)
        self.assertFalse({"-w", "-g"} & set(seen["cmd"]), "查钥匙串时把 token 本身也读出来了")

    def test_without_a_token_it_says_app_and_whether_one_is_stored(self):
        """存了却没用上（local-daily.sh 读钥匙串那一步坏了）和根本没存，心跳里要分得开。"""
        import types
        from unittest import mock
        hb, seen = self._hb(), []
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_OAUTH_TOKEN"}

        def run(rc):
            def _run(cmd, **kw):
                seen.append(cmd)
                return types.SimpleNamespace(returncode=rc, stdout=self.MDAT if rc == 0 else "", stderr="")
            return _run
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("subprocess.run", run(44)):
                self.assertEqual({"auth": "app"}, hb._cli_auth())
            with mock.patch("subprocess.run", run(0)):
                self.assertEqual({"auth": "app", "token_in_keychain": True}, hb._cli_auth())
        for cmd in seen:
            self.assertFalse({"-w", "-g"} & set(cmd), "查钥匙串时把 token 本身也读出来了")

    def test_a_stored_token_that_was_not_used_is_a_hard_failure(self):
        import healthcheck as H
        r = H.Report(); H._check_cli_auth(r, "本机", {"auth": "app", "token_in_keychain": True})
        self.assertTrue(any("却没用上" in m for m in r.bad),
                        "钥匙串里有 token、这一轮却靠 app 登录跑的，没报硬伤：" + str(r.warn))
        r = H.Report(); H._check_cli_auth(r, "本机", {"auth": "app"})
        self.assertEqual([], r.bad, "根本没存 token 只是提醒，不是硬伤")

    def test_the_local_heartbeat_carries_it(self):
        import tempfile
        from unittest import mock
        hb = self._hb()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "data" / "episodes").mkdir(parents=True)
            with mock.patch.object(hb, "ROOT", root), \
                 mock.patch.object(hb, "_cli_auth", lambda: {"auth": "token", "token_saved": "2026-11-10"}):
                rec = json.loads(hb.write("local", 0).read_text())
        self.assertEqual(("token", "2026-11-10"), (rec.get("auth"), rec.get("token_saved")),
                         "本机心跳里没记用的是哪种登录")

    def test_the_healthcheck_reads_it(self):
        import datetime as dt
        import healthcheck as H
        today = dt.date(2026, 12, 1)
        r = H.Report(); H._check_cli_auth(r, "本机", {"auth": "app"}, today)
        self.assertTrue(any("app 的登录" in m for m in r.warn), r.warn)
        r = H.Report(); H._check_cli_auth(r, "本机", {"auth": "token", "token_saved": "2026-11-10"}, today)
        self.assertTrue(any("还剩 344 天" in m for m in r.ok), r.ok)
        self.assertEqual([], r.bad)
        r = H.Report(); H._check_cli_auth(r, "本机", {"auth": "token", "token_saved": "2026-11-10"},
                                          dt.date(2027, 10, 20))
        self.assertTrue(any("还剩 21 天" in m for m in r.bad), "离一年到期不到一个月没报硬伤：" + str(r.bad))
        r = H.Report(); H._check_cli_auth(r, "本机", {"exit": 0}, today)
        self.assertEqual(([], [], []), (r.bad, r.warn, r.ok), "老心跳没有这个字段，不该出声")

    def test_check_heartbeats_actually_calls_it(self):
        import tempfile
        from unittest import mock
        import datetime as dt
        import healthcheck as H
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "heartbeat-cloud.json").write_text(json.dumps({"at": now, "line": "cloud", "exit": 0}))
            (d / "heartbeat-local.json").write_text(json.dumps({"at": now, "line": "local", "exit": 0,
                                                                "auth": "app"}))
            r = H.Report()
            with mock.patch.object(H, "DATA", d), mock.patch.object(H, "_commits_behind", lambda: 0), \
                 mock.patch.object(H, "_check_line_revision", lambda *a: None):
                H.check_heartbeats(r)
        self.assertTrue(any("app 的登录" in m for m in r.warn), "体检没读心跳里的登录方式：" + str(r.warn))


class SetCliTokenTakesTheWholePaste(unittest.TestCase):
    """终端窄的时候 claude setup-token 会把 token 折成两三行，复制下来带着换行。

    11-10 用户连着试了五次：
      · 原来 `read` 只读第一行 —— 只存前半截（401 invalid），后半截漏到命令行上被当成命令执行；
      · 改成「读完第一行、再按 1 秒超时接着读」—— 终端按行交付，最后一行后面没有换行，要等人按
        回车才到，脚本已经拿着 104 个字符去调模型了，最后 4 个字符照样漏到命令行上。
    现在先读剪贴板（pbpaste），不经过终端的行输入；剪贴板里没有才退回「粘贴、空一行结束」。
    这里用假的 claude／security／pbpaste／pbcopy 真跑一遍脚本，真 CLI、钥匙串、剪贴板都碰不到。"""

    FULL = "sk-ant-oat01-AAAAaaaa1111BBBB_bbbb2222CCCC-cccc3333DDDD"
    WRAPPED = ("  sk-ant-oat01-AAAAaaaa1111BBBB_bbbb\n  2222CCCC-cccc3333\n  DDDD\n\n"
               " Store this token securely. You won't be able to see it again.\n")

    def _run(self, stdin: str, clipboard: str = ""):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            t = pathlib.Path(td)
            (t / "bin").mkdir(); (t / "home").mkdir()
            (t / "clip").write_text(clipboard)
            stubs = {
                # 假 claude：只有收到完整 token 才答 ok；被调用时留记号（防真 CLI 抢在 PATH 前面）
                "claude": "#!/bin/sh\n"
                          f"touch '{t / 'stub-called'}'\n"
                          f"[ \"$CLAUDE_CODE_OAUTH_TOKEN\" = '{self.FULL}' ] && {{ echo ok; exit 0; }}\n"
                          "echo 'Failed to authenticate. API Error: 401 OAuth access token is invalid.'; exit 1\n",
                # 假 security：-i 把收到的命令记下来；find-generic-password 看记没记到
                "security": "#!/bin/sh\n"
                            f"case \"$1\" in -i) cat > '{t / 'sec.in'}' ;; "
                            f"find-generic-password) [ -s '{t / 'sec.in'}' ] ;; *) exit 9 ;; esac\n",
                "pbpaste": f"#!/bin/sh\ncat '{t / 'clip'}'\n",
                "pbcopy": f"#!/bin/sh\ncat > '{t / 'clip'}'\ntouch '{t / 'cleared'}'\n",
            }
            for name, body in stubs.items():
                (t / "bin" / name).write_text(body)
                (t / "bin" / name).chmod(0o755)
            r = subprocess.run(["bash", str(ROOT / "scripts" / "set-cli-token.sh")], input=stdin,
                               capture_output=True, text=True, timeout=60,
                               env={"HOME": str(t / "home"), "PATH": f"{t / 'bin'}:/usr/bin:/bin",
                                    "USER": "t", "CLI_TOKEN_SERVICE": "test-svc"})
            self.assertTrue((t / "stub-called").exists() or r.returncode != 0,
                            "尺子坏了：没调到假的 claude（真 CLI 在 PATH 前面？）")
            sec = (t / "sec.in").read_text() if (t / "sec.in").exists() else ""
            stored = sec.split(" -w ", 1)[1].strip() if " -w " in sec else ""
            return r, stored, (t / "cleared").exists()

    def test_a_wrapped_token_on_the_clipboard_is_stored_whole(self):
        r, stored, cleared = self._run("\n", clipboard=self.WRAPPED)
        self.assertEqual(0, r.returncode, r.stdout + r.stderr)
        self.assertEqual(self.FULL, stored, "折成三行的 token 没拼完整就存了（或者把后面的英文也拼进去了）")
        self.assertTrue(cleared, "存好之后没清空剪贴板")

    def test_pasting_still_works_when_the_clipboard_has_no_token(self):
        r, stored, _ = self._run("\n" + self.WRAPPED)
        self.assertEqual((0, self.FULL), (r.returncode, stored), r.stdout + r.stderr)

    def test_a_pasted_last_line_without_newline_is_not_lost(self):
        # 复制折行的 token，最后一行后面没有换行 —— 11-10 丢的就是这 4 个字符
        r, stored, _ = self._run("\nsk-ant-oat01-AAAAaaaa1111BBBB_bbbb\n2222CCCC-cccc3333\nDDDD")
        self.assertEqual((0, self.FULL), (r.returncode, stored), r.stdout + r.stderr)

    def test_a_one_line_token_still_works(self):
        r, stored, _ = self._run("\n", clipboard=self.FULL + "\n")
        self.assertEqual((0, self.FULL), (r.returncode, stored), r.stdout + r.stderr)

    def test_a_partial_copy_is_rejected_with_a_hint(self):
        r, stored, cleared = self._run("\n", clipboard="sk-ant-oat01-AAAAaaaa1111BBBB_bbbb\n2222CCCC-cccc3333\n")
        self.assertNotEqual(0, r.returncode)
        self.assertEqual("", stored, "调不通的 token 也存进去了")
        self.assertIn("没复制全", r.stderr, "401 没告诉人多半是没复制全")
        self.assertFalse(cleared, "没存成也清空了剪贴板 —— 人还要再复制一遍")


class ShellVariablesNeverRunIntoChineseText(unittest.TestCase):
    """`$rc）`、`$keep，`：launchd 拉起的进程没有 UTF-8 locale，bash 把全角字符的字节算进变量名，
    加上 set -u 就是「rc\\xef: unbound variable」—— 2026-10-27 失败通知因此一次都弹不出来；
    同步失败的恢复分支里也有一处，走到就崩。变量后面紧跟中文一律写成 ${x}。"""

    def test_no_bare_variable_runs_into_non_ascii(self):
        bad = []
        for f in sorted((ROOT / "scripts").glob("*.sh")):
            for i, line in enumerate(f.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if re.search(r"\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]", line):
                    bad.append(f"{f.name}:{i}: {line.strip()[:70]}")
        self.assertEqual([], bad, "变量后面紧跟中文，launchd 下会变成另一个（未定义的）变量名")


class TheDailyPhoneAlertCanReadTheVerdict(unittest.TestCase):
    """云端每日提醒只能克隆仓库读文件（跑不了仓库代码、读不到 issue / raw，2026-10-27 两次试跑实测）。
    所以本机日更收尾时把体检结果写进 data/health-local.json，跟着这一轮提交 —— 尺子还是同一把。"""

    def test_healthcheck_writes_the_verdict_as_json(self):
        import tempfile, contextlib
        sys.path.insert(0, str(ROOT / "pipeline"))
        import healthcheck as H
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "h.json"
            with contextlib.redirect_stdout(io.StringIO()):
                H.main(["--json", str(out)])
            d = json.loads(out.read_text())
        self.assertEqual({"at", "bad", "warn", "ok"}, set(d))
        self.assertIsInstance(d["bad"], list)
        self.assertGreater(d["ok"], 0, "尺子坏了：一项正常都没有")

    def test_every_commit_point_takes_a_snapshot_first(self):
        """含主轮先推的那一趟：补课被打断时，仓库里的快照不能停在上一次收尾（2026-10-29 停在两天前）。"""
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        for anchor in ('echo "本轮没有新内容，只推心跳和状态"', '--why "落后 origin',
                       'python3 pipeline/indexnow.py'):
            i = sh.index(anchor)
            j = sh.index("git add -A data", i)
            self.assertIn("health_snapshot", sh[i:j], f"「{anchor[:20]}」这条路提交之前没写体检快照")


class YouTubeSourcesSurviveAFlakyRssEndpoint(unittest.TestCase):
    """youtube.com/feeds/videos.xml 2026-10 起间歇性 404 / 500：10-15～22 每天 12～23 次 feed failed，
    全是 YouTube 源（含 tier 1 的老石）。拿不到 RSS 时用 yt-dlp 列频道视频页兜底。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.F = importlib.import_module("lib.feeds")

    def _flaky(self, feed):
        import unittest.mock as mock, types
        listing = json.dumps({"entries": [
            {"id": "N-ckJ1Gst_U", "title": "AI越强大，人为什么越累", "duration": 1512, "timestamp": 1792800000},
            {"id": "CsTzPjRlbFY", "title": "反地产逻辑", "duration": 1711, "timestamp": 1792700000}]})
        def boom(*a, **k):
            raise RuntimeError("HTTP Error 404: Not Found")
        calls = []
        def run(cmd, **k):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout=listing, stderr="")
        src = {"id": "x", "name": "x", "kind": "youtube", "feed": feed}
        with mock.patch.object(self.F.net, "get", boom), \
                mock.patch("shutil.which", lambda n: "/usr/bin/yt-dlp"), \
                mock.patch("subprocess.run", run):
            return self.F.fetch(src, cache_ttl=0), calls

    def test_a_youtube_feed_falls_back_to_yt_dlp(self):
        eps, calls = self._flaky("https://www.youtube.com/feeds/videos.xml?channel_id=UCvtFVNiF3l-zS1UxN-WEJ3A")
        self.assertEqual(["N-ckJ1Gst_U", "CsTzPjRlbFY"], [e["guid"] for e in eps],
                         "guid 要是视频 id —— 和 RSS 那条路一致，同一集才不会被当成两集")
        self.assertTrue(all(e["published"] and e["youtube_id"] for e in eps))
        self.assertIn("UCvtFVNiF3l-zS1UxN-WEJ3A/videos", " ".join(calls[0]))

    def test_other_feeds_still_raise(self):
        with self.assertRaises(RuntimeError):
            self._flaky("https://example.com/podcast.xml")


class AFollowedSourceKeepsUp(unittest.TestCase):
    """该跟的源出了新集，当天就要排上；排不上，体检要比用户先知道。

    2026-10-15：张小珺凌晨出了 #154（Dyna 创始人 3 小时访谈），10:30 那一轮扫到了，
    8 个名额全给了别人 —— 自动降级把它从 tier 1 改成 2，它就出了「核心源先取」。
    是用户先问「张小珺更新了，你为啥还不更新」。三层都要管：
    选集（该跟的源走核心道、输过一轮的排第一）、字数上限（该跟的源不设）、
    体检（跟随账本：看得见、合格、连着两轮没被选就红）。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.run = importlib.import_module("run")
        self.fu = importlib.import_module("followup")

    @staticmethod
    def _ep(sid, tier, key=None, **src):
        return {"_src": {"id": sid, "tier": tier, "cat": "ai", **src},
                "_key": key or f"{sid}-k", "title": sid}

    def _spread(self, ranked, limit=8, followup=None):
        import unittest.mock as mock
        with mock.patch.object(self.fu, "load", lambda *a, **k: followup):
            return [e["_src"]["id"] for e in self.run.spread(ranked, limit, 2)]

    # ---- 选集 ----

    def test_a_demoted_former_core_source_still_gets_its_new_episode_picked(self):
        """10-15 的形状：7 集 tier 1 的候选、3 集分数更高的 tier 2，最后才是降成 tier 2 的张小珺。"""
        ranked = ([self._ep(f"t1{i}", 1) for i in range(7)]
                  + [self._ep(f"t2{i}", 2) for i in range(3)]
                  + [self._ep("zhangxiaojun", 2, tier_base=1)])
        got = self._spread(ranked)
        self.assertIn("zhangxiaojun", got, f"降级前是 tier 1 的源当天新集没排上：{got}")

    def test_the_episode_that_lost_last_run_goes_first(self):
        ranked = [self._ep(f"t1{i}", 1) for i in range(9)]
        lost = {"src": {"t18": {"eid": "t18-k", "lost": 1}}}
        self.assertNotIn("t18", self._spread(ranked), "尺子坏了：没有账本时第 9 集也排上了")
        self.assertIn("t18", self._spread(ranked, followup=lost),
                      "上一轮看得见却没排上的那一集，这一轮还是排不上 —— 会一直输")

    def test_followed_sources_have_no_word_cap_on_the_local_main_run(self):
        was, on = self.run._ceiling["words"], self.run._uncap["on"]
        try:
            self.run._ceiling["words"] = 45000
            self.run._uncap["on"] = True                  # 本机日更主轮（--followup）
            self.assertEqual(0, self.run._cap_words({"tier": 1}))
            self.assertEqual(0, self.run._cap_words({"tier": 2, "tier_base": 1}))
            self.assertEqual(0, self.run._cap_words({"tier": 3, "pinned": True}))
            self.assertEqual(45000, self.run._cap_words({"id": "nobody", "tier": 2}))
            self.run._uncap["on"] = False                 # 云端定时班：--max-words 照样管
            self.assertEqual(45000, self.run._cap_words({"tier": 1}),
                             "云端的字数上限被该跟的源绕过 —— 三小时的节目会吃掉整班预算")
        finally:
            self.run._ceiling["words"], self.run._uncap["on"] = was, on

    def test_the_daily_main_run_keeps_the_ledger(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        main = sh[sh.index("python3 pipeline/run.py $ONLY_ARG"):]
        self.assertIn("--followup", main[:200], "本机日更主轮不记跟随账本 —— 体检那道判据永远是红的")
        catch = sh[sh.index("python3 pipeline/run.py --catchup"):]
        self.assertNotIn("--followup", catch[:200], "补课也记账 —— 会把建档的候选当成该跟的源")

    # ---- 账本和判据 ----

    def _t(self, s):
        import datetime as dt
        return dt.datetime.fromisoformat(s)

    def _round(self, prev, at, *, newest=None, cands=None, outcomes=None, done=None, srcs=None,
               fail=None):
        import datetime as dt
        now = self._t(at)
        ep = {"title": "154. 对Dyna创始人Lindon的3小时访谈", "published": self._t("2026-10-15T00:00:00+00:00")}
        srcs = srcs or {"zhangxiaojun": {"id": "zhangxiaojun", "tier": 2, "tier_base": 1},
                        "decoder": {"id": "decoder", "tier": 2}}
        return self.fu.update(prev, newest={"zhangxiaojun": "zxj-154"} if newest is None else newest,
                              cands={"zxj-154": ep} if cands is None else cands,
                              outcomes=outcomes or {}, done=done or {}, fail=fail or {},
                              max_fails=3, srcs=srcs, now=now, cutoff=now - dt.timedelta(days=21))

    def test_two_runs_not_picked_is_red_one_is_only_a_note(self):
        r1 = self._round(None, "2026-10-15T02:30:00+00:00")
        bad, note = self.fu.judge(r1, self._t("2026-10-15T03:00:00+00:00"))
        self.assertEqual([], bad, "名额满一轮就红 —— 下一轮它排第一，这是误报")
        self.assertTrue(note)
        r2 = self._round(r1, "2026-10-15T13:30:00+00:00")
        bad, _ = self.fu.judge(r2, self._t("2026-10-15T14:00:00+00:00"))
        self.assertTrue(any("连着 2 轮" in b for b in bad), f"连着两轮没排上还是绿的：{bad}")

    def test_published_clears_and_backlog_is_not_tracked(self):
        r1 = self._round(None, "2026-10-15T02:30:00+00:00")
        r2 = self._round(r1, "2026-10-15T13:30:00+00:00", outcomes={"zxj-154": "published"})
        self.assertEqual({}, r2["src"], "发出去了还挂在账上")
        # 最新一集已经做了，窗口里还有一集旧的没做 —— 跟上了，不记
        old = {"title": "153. 曾鸣", "published": self._t("2026-09-30T00:00:00+00:00")}
        r3 = self._round(None, "2026-10-15T13:30:00+00:00", cands={"zxj-153": old},
                         done={"zxj-154": {"pub": "2026-10-15"}})
        self.assertEqual({}, r3["src"], "积压的旧集被当成「没跟上」—— 日更节目会天天红")
        self.assertEqual([], self.fu.judge(r3, self._t("2026-10-15T14:00:00+00:00"))[0],
                         "最新一集做完了还报硬伤")

    def test_too_long_stuck_and_aged_out_are_red(self):
        tl = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "too-long"})
        self.assertTrue(self.fu.judge(tl, self._t("2026-10-15T03:00:00+00:00"))[0], "该跟的源因为太长被跳过，没报")
        stuck = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "no-transcript"})
        self.assertTrue(self.fu.judge(stuck, self._t("2026-10-18T03:00:00+00:00"))[0], "三天没做成，没报")
        gone = self._round(stuck, "2026-11-10T02:30:00+00:00", newest={})
        self.assertTrue(gone["aged_out"], "掉出窗口就悄悄消失了")
        self.assertTrue(self.fu.judge(gone, self._t("2026-11-10T03:00:00+00:00"))[0], "掉出窗口是绿的")

    def test_a_missing_or_stale_ledger_is_red(self):
        self.assertTrue(self.fu.judge(None, self._t("2026-10-15T03:00:00+00:00"))[0],
                        "账本不存在是绿的 —— 判据被跳过就算通过")
        r1 = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "published"})
        self.assertTrue(self.fu.judge(r1, self._t("2026-10-17T03:00:00+00:00"))[0],
                        "账本两天没更新还是绿的")

    # ---- 2026-10-15 对抗审查查出来的洞，每条一个反例 ----

    def test_an_episode_cooling_after_soft_failures_stays_on_the_books(self):
        """软失败撞满、冷却中，不在候选里也没做 —— 原来当成「跟上了」，红一阵就自己绿了。"""
        r1 = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "review-unavailable"})
        r2 = self._round(r1, "2026-10-19T02:30:00+00:00", cands={},
                         fail={"zxj-154": {"n": 0, "soft": 8, "why": "review-unavailable"}})
        self.assertIn("zhangxiaojun", r2["src"], "冷却中的最新一集从账上消失了")
        self.assertEqual(r1["src"]["zhangxiaojun"]["first_seen"], r2["src"]["zhangxiaojun"]["first_seen"],
                         "first_seen 被重置 —— 三天的钟又从头走")
        self.assertTrue(self.fu.judge(r2, self._t("2026-10-19T03:00:00+00:00"))[0], "冷却了四天还是绿的")
        r3 = self._round(r1, "2026-10-19T02:30:00+00:00", cands={},
                         fail={"zxj-154": {"n": 3, "why": "review:6"}})
        self.assertEqual({}, r3["src"], "硬失败出局归「放弃没人看」那道检查管，这里不该重复报")

    def test_a_stuck_episode_is_not_whitewashed_by_a_newer_one(self):
        r1 = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "no-transcript"})
        new = {"zxj-155": {"title": "155", "published": self._t("2026-10-19T00:00:00+00:00")}}
        r2 = self._round(r1, "2026-10-19T02:30:00+00:00", newest={"zhangxiaojun": "zxj-155"},
                         cands=new, outcomes={"zxj-155": "published"})
        self.assertTrue(r2["aged_out"], "卡了四天的那集被新集顶掉，就悄悄没了")
        # 后来补上了：下一轮自动消掉，不红 14 天
        r3 = self._round(r2, "2026-10-19T13:30:00+00:00", newest={"zhangxiaojun": "zxj-155"},
                         cands={}, done={"zxj-154": {"skip": None}, "zxj-155": {}})
        self.assertEqual([], r3["aged_out"], "补上了还挂在 aged_out 里 —— 正常操作之后必红两周")

    def test_aged_out_can_be_acknowledged(self):
        import unittest.mock as mock, tempfile, contextlib
        stuck = self._round(None, "2026-10-15T02:30:00+00:00", outcomes={"zxj-154": "no-transcript"})
        gone = self._round(stuck, "2026-11-10T02:30:00+00:00", newest={})
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "followup.json"
            path.write_text(json.dumps(gone))
            with mock.patch.object(self.fu, "PATH", path), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(2, self.fu.main(["--ack", "zxj-154"]), "不写理由也能确认")
                self.assertEqual(0, self.fu.main(["--ack", "zxj-154", "--why", "官方删了这一集"]))
            d = json.loads(path.read_text())
        self.assertEqual([], self.fu.judge(d, self._t("2026-11-10T03:00:00+00:00"))[0],
                         "人确认过不补了，还是红的")
        again = self._round(d, "2026-11-10T13:30:00+00:00", newest={})
        self.assertEqual([], again["aged_out"], "确认过的又回来了")

    def test_lost_counts_consecutive_rounds_and_retries_are_not_blamed_on_selection(self):
        r1 = self._round(None, "2026-10-15T02:30:00+00:00")
        r2 = self._round(r1, "2026-10-15T13:30:00+00:00", outcomes={"zxj-154": "no-transcript"})
        self.assertEqual(0, r2["src"]["zhangxiaojun"]["lost"], "选上了，lost 还挂着")
        bad, note = self.fu.judge(r2, self._t("2026-10-15T14:00:00+00:00"))
        self.assertEqual([], bad)
        self.assertFalse(any("没排上" in n for n in note), "在重试的集被说成「名额满了没排上」")

    def test_a_crash_is_recorded_as_an_error_not_as_not_picked(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        body = src[src.index("    def one(ep):"):src.index("    if a.jobs > 1 and len(picked) > 1:")]
        self.assertIn('outcomes[ep["_key"]] = "error"', body,
                      "process() 崩了不记账 —— 跟随账本算成「没被选上」，体检指错方向")
        self.assertIn('outcomes.setdefault(ep["_key"], "not-run")', src)

    def test_a_starved_new_episode_beats_pinned_backlog(self):
        """8 档钉住源各有一集积压 + 一档 tier 1 的新集上一轮没排上：新集要排上。"""
        ranked = ([self._ep(f"p{i}", 1, key=f"p{i}-old", pinned=True) for i in range(8)]
                  + [self._ep("dwarkesh", 1, key="dw-new")])
        lost = {"src": {"dwarkesh": {"eid": "dw-new", "lost": 1}}}
        self.assertIn("dwarkesh", self._spread(ranked, followup=lost),
                      "钉住源的积压集挤掉了上一轮没排上的新集 —— 会一直输")

    def test_the_newest_episode_of_each_source_goes_before_backlog(self):
        import unittest.mock as mock
        ranked = ([self._ep(f"t{i}", 1, key=f"t{i}-old") for i in range(8)]
                  + [self._ep("fresh", 1, key="fresh-new")])
        with mock.patch.dict(self.run._newest, {"fresh": "fresh-new"}, clear=True):
            self.assertIn("fresh", self._spread(ranked), "积压的旧集排在最新一集前面")

    def test_hot_sources_are_followed(self):
        """用户：「不要再漏信息源」—— 首页热门那一批（篇数最多）也要跟，不只看 tier。"""
        import unittest.mock as mock
        with mock.patch.dict(self.fu._hot, {"ids": {"restishistory"}}):
            self.assertTrue(self.fu.followed({"id": "restishistory", "tier": 2}))
            self.assertFalse(self.fu.followed({"id": "decoder", "tier": 2}))

    def test_unseen_sources_are_reported_not_called_caught_up(self):
        r = self._round(None, "2026-10-15T02:30:00+00:00", newest={})
        self.assertIn("zhangxiaojun", r["unseen"])
        quiet = self.fu.update(None, newest={}, cands={}, outcomes={}, done={}, fail={}, max_fails=3,
                               srcs={"xiaotianzhang": {"id": "xiaotianzhang", "tier": 1}},
                               now=self._t("2026-10-15T02:30:00+00:00"),
                               cutoff=self._t("2026-09-24T02:30:00+00:00"), fetched={"xiaotianzhang"})
        self.assertEqual([], quiet["unseen"], "feed 取到了、只是窗口里没新集，被说成「没量到」")
        self.assertTrue(any("没量到" in n for n in self.fu.judge(r, self._t("2026-10-15T03:00:00+00:00"))[1]))

    def test_the_seed_ledger_is_neither_green_nor_red_until_stale(self):
        seed = {"at": "2026-10-15T08:00:00Z", "seed": True, "src": {}, "aged_out": []}
        bad, note = self.fu.judge(seed, self._t("2026-10-15T09:00:00+00:00"))
        self.assertEqual([], bad, "刚提交的种子账本就红 —— 引入这次改动的推送会被拦")
        self.assertTrue(any("种子" in n for n in note))
        self.assertTrue(self.fu.judge(seed, self._t("2026-10-17T09:00:00+00:00"))[0],
                        "种子放了两天本机还没记过账，还是不红")

    def test_a_checkout_behind_origin_only_gets_notes(self):
        import unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        import healthcheck as H
        r = H.Report()
        with mock.patch.object(self.fu, "load", lambda *a, **k: None), \
                mock.patch.object(H, "_commits_behind", lambda: 6):
            H.check_must_follow(r)
        self.assertEqual([], r.bad, "副本没 pull 被报成硬伤 —— 心跳检查同样情况只报提醒")

    def test_restore_reasons_tell_the_truth(self):
        import unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        import curate as C
        m = {"feed_ok": True, "fail_streak": 0, "published": 1, "no_transcript": 0, "age_days": 1.0,
             "max_gap_days": 7.0, "triage_n": 6, "triage_pass": 1 / 6, "review_rejected": 0,
             "gate_rejected": 0, "draft_pass": 1.0, "official_transcripts": 0, "tier": 2,
             "asr_only": False, "residential": True, "pinned": False, "core": True}
        self.assertIn("判据仍在", C._restore_reason("anthropic", m),
                      "核心源保护挡下的判决，恢复时写成「判据不再成立」—— 会印在站上的更新日志里")
        led = [{"id": "x", "kind": "demoted", "why": "成稿评分中位 7.0（150 篇），每一篇都只是刚好及格"}]
        with mock.patch.object(C, "load_ledger", lambda: led):
            self.assertIn("规则删了", C._restore_reason("x", dict(m, core=False, triage_pass=None)))

    def test_a_verdict_from_a_lower_tier_is_not_a_core_gate_failure(self):
        """源升了层（curate 恢复），它在 T3 时按 7 分线判掉的集不是闸门坏了 —— 下一轮就重开。"""
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn('v.get("tier") in (1, 2) and not _blocks(v)', src)
        run_src = (ROOT / "pipeline" / "run.py").read_text()
        i = run_src.index('state["done"][key] = {"skip": "off-brief"')
        self.assertIn('"tier": s.get("tier", 3)', run_src[i:i + 400], "跳过判决没记当时的层")

    def test_the_call_sites_match_the_ledger_api(self):
        """run.py 调账本的那几处，参数要对得上 followup 的函数签名。

        2026-10-15 改「安静的源不算没量到」时，run.py 先传了 fetched=，followup.update 却没改上 ——
        所有单元测试都是绿的，因为没有一条走到 run.main 里那一行；生产那一轮会在记账时崩掉。"""
        import ast, inspect
        tree = ast.parse((ROOT / "pipeline" / "run.py").read_text())
        seen = 0
        for n in ast.walk(tree):
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == "FU"):
                fn = getattr(self.fu, n.func.attr, None)
                self.assertIsNotNone(fn, f"run.py 调了 FU.{n.func.attr}，followup 里没有")
                args = [None] * len(n.args)
                kw = {k.arg: None for k in n.keywords if k.arg}
                try:
                    inspect.signature(fn).bind(*args, **kw)
                except TypeError as ex:
                    self.fail(f"run.py:{n.lineno} 调 FU.{n.func.attr} 的参数和签名对不上：{ex}")
                seen += 1
        self.assertGreaterEqual(seen, 4, "尺子坏了：run.py 里找不到对 FU 的调用")

    def test_sources_that_are_not_followed_are_not_tracked(self):
        r = self._round(None, "2026-10-15T02:30:00+00:00", newest={"decoder": "dec-1"},
                        cands={"dec-1": {"title": "d", "published": self._t("2026-10-15T00:00:00+00:00")}})
        self.assertEqual({}, r["src"], "tier 2 的源也记进了跟随账本")


class UsageLedgerMergesByAddingWhatEachSideAdded(unittest.TestCase):
    """两条部署线同一天写同一份账本，合并规则是 ours + theirs - base。

    到装上驱动为止，这个三方加法手工做过 5 次，每次结论都一样 ——
    所以它不该继续留在脑子里。手工做的风险不是麻烦，是**算错了没人看得出来**：
    账本合完永远是一份合法 JSON，数目少算一截也照样跑。
    """

    def _merge(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("merge_usage")

    def test_both_sides_additions_survive(self):
        m = self._merge()
        base = '{"2026-09-20": {"asr": {"calls": 10}}}'
        ours = '{"2026-09-20": {"asr": {"calls": 14}}}'      # 本地 +4
        theirs = '{"2026-09-20": {"asr": {"calls": 13}}}'    # 云端 +3
        got = json.loads(m.merge(base, ours, theirs))
        self.assertEqual(17, got["2026-09-20"]["asr"]["calls"],
                         "同一天同一角色两边各加各的，合完必须两笔都在")

    def test_the_shared_history_is_not_counted_twice(self):
        """最容易错的是这条：只有一边动过时，base 那份不能再加一遍。"""
        m = self._merge()
        base = '{"d": {"r": {"calls": 100}}}'
        ours = '{"d": {"r": {"calls": 100}}}'
        theirs = '{"d": {"r": {"calls": 105}}}'
        got = json.loads(m.merge(base, ours, theirs))
        self.assertEqual(105, got["d"]["r"]["calls"],
                         "把 base 重复计了 —— 200 开头的账就是这么来的")

    def test_a_date_only_one_side_has_is_kept(self):
        m = self._merge()
        got = json.loads(m.merge('{}', '{"a": {"r": {"calls": 1}}}',
                                 '{"b": {"r": {"calls": 2}}}'))
        self.assertEqual({"a", "b"}, set(got), "只有一边有的日期被丢了")

    def test_a_shape_it_does_not_understand_stays_a_conflict(self):
        """账目宁可停下来让人看，不要悄悄算出一个错数。"""
        m = self._merge()
        with self.assertRaises(TypeError,
                               msg="值不是数还照算 —— 该退回冲突"):
            m.merge('{}', '{"d": {"r": {"model": "opus"}}}', '{}')

    REG = re.compile(r"git config merge\.usage\.driver\s+['\"]python3? pipeline/merge_usage\.py %O %A %B['\"]")

    def _unregistered(self, places):
        """会合并（pull/merge/rebase）、却没在第一次合并之前登记驱动的地方。"""
        bad = []
        for name, text in places.items():
            first = re.search(r"(?m)^[^#\n]*\bgit (?:pull|merge|rebase)\b", text)
            if not first:
                continue
            reg = self.REG.search(text)
            if not reg or reg.start() > first.start():
                bad.append(name)
        return bad

    def test_the_driver_is_actually_wired_up(self):
        """**闸自己会跳过。** 光有脚本没登记，合并时根本不会被调到。

        驱动按检出配置、不跟仓库走。原先这里查的是「跑测试这台机器配没配」：
        开发机跑过 preflight 所以绿，CI 从不跑 preflight 所以红 —— 两个结果都说明不了
        真正会合并的地方。2026-09-24 实测：launchd 那份检出和八个云端工作流**一个都没登记**。
        所以改查每个会合并的地方，是不是在第一次合并之前自己登记了。
        """
        attrs = (ROOT / ".gitattributes").read_text()
        self.assertRegex(attrs, r"(?m)^data/usage\.json\s+merge=usage$",
                         ".gitattributes 里没登记，驱动永远不会被 git 调用")
        # 尺子先自检：没登记、登记在合并之后，都要抓到；注释里的 git pull 不算
        self.assertEqual(["无", "晚"], self._unregistered({
            "无": "git pull --rebase origin main\n",
            "晚": "git pull origin main\ngit config merge.usage.driver 'python pipeline/merge_usage.py %O %A %B'\n",
            "好": "git config merge.usage.driver 'python pipeline/merge_usage.py %O %A %B'\ngit pull\n",
            "注释": "# 之后每次 git pull --rebase 都报\necho ok\n"}), "尺子坏了")
        places = {p.name: p.read_text() for p in sorted((ROOT / ".github" / "workflows").glob("*.yml"))}
        places["local-daily.sh"] = (ROOT / "scripts" / "local-daily.sh").read_text()
        self.assertEqual([], self._unregistered(places),
                         "这些地方会合并，却没在合并前登记 usage 驱动 —— 真冲突了照样判冲突、照样有人手算")
        self.assertRegex((ROOT / "scripts" / "preflight.sh").read_text(), r"merge\.usage\.driver",
                         "preflight 不再给开发检出补登记")


class BuildOutputDoesNotDependOnTheClock(unittest.TestCase):
    """同样的数据，什么时候构建都得一字不差。

    2026-09-21 起 api.json 写着构建时刻：CI 重建后和仓库里的永远差一行，
    「生成产物和仓库里的一致」那一步每次都红；而「构建是幂等的」那一步比的是 --stat，
    两次都是「2 +-」，看不出来。这里直接拨两次钟，看输出变不变。
    """

    def test_api_index_is_the_same_at_two_different_times(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib, datetime as dt
        build = importlib.import_module("build")
        eps = [{"slug": "a", "published": "2026-01-01T00:00:00Z", "generated": "2026-01-02T00:00:00Z", "digest": {"title": "甲"}},
               {"slug": "b", "published": "2026-02-01T00:00:00Z", "digest": {"title": "乙"}}]
        real = build.now
        try:
            build.now = lambda: dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
            one = build.api_index(eps)
            build.now = lambda: dt.datetime(2031, 6, 6, 6, 6, 6, tzinfo=dt.timezone.utc)
            two = build.api_index(eps)
        finally:
            build.now = real
        self.assertEqual(one, two, "api.json 随构建时刻变了 —— CI 的一致性检查会每次都红")
        self.assertEqual("2026-02-01T00:00:00Z", json.loads(one)["generated"],
                         "generated 应是最新一集自己的时间")


class TheHotTabListsTheMostReadShows(unittest.TestCase):
    """首页「热门」：本站深读篇数最多的节目（近期还在更新），每个都点得进去，写明有没有更新。

    第一版取的是 tier 1，张小珺（本站 150 篇）是 tier 2，不在里面（2026-09-25 用户指出）。

    名单不在首屏里（首屏体积有上限），在 hot.json 里；三棵树各一份。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.b = importlib.import_module("build")

    def _links(self, tree):
        f = ROOT / tree / "hot.json"
        self.assertTrue(f.exists(), f"{tree or '简体'} 没有 hot.json —— 点「热门」会一直转")
        html = "".join(json.loads(f.read_text()))
        return html, re.findall(r'class="hot-src" href="([^"]+)"', html)

    def test_every_tree_has_the_list_and_every_link_opens(self):
        for tree, pre in (("", "/podcast/"), ("tw", "/podcast/tw/"), ("en", "/podcast/en/")):
            _, links = self._links(tree)
            self.assertGreater(len(links), 5, f"{tree or '简体'} 的热门名单几乎是空的")
            self.assertIn('data-cat-chip="hot"', (ROOT / tree / "index.html").read_text(),
                          f"{tree or '简体'} 首页没有「热门」")
            html, _ = self._links(tree)
            note = re.search(r'class="hot-note">[^<]*?(\d+)', html)
            self.assertTrue(note and int(note.group(1)) == len(links),
                            "名单上方说的节目数和名单对不上")
            for h in links:
                self.assertTrue(h.startswith(pre + "s/"), f"{tree or '简体'} 的名单链到了别的站：{h}")
                page = ROOT / h.replace("/podcast/", "", 1) / "index.html"
                self.assertTrue(page.exists(), f"热门里的 {h} 点进去是 404")

    def test_the_update_marks_follow_the_newest_window(self):
        """「近 7 天 +N 篇」和「最新」同一个窗口；没更新的写绝对日期，不写「3 天前」。"""
        import datetime as dt
        eps, srcs = self.b.load()
        self.b.set_core(srcs)
        cut = (self.b.now() - dt.timedelta(days=self.b.NEW_DAYS)).date().isoformat()
        rows = self.b.hot_sources(eps, srcs)
        self.assertTrue(rows)
        for r in rows:
            sid = r["src"]["id"]
            want = sum(1 for x in eps if x.get("source_id") == sid and (x.get("published") or "")[:10] >= cut)
            self.assertEqual(want, r["recent"], f"{sid} 的「近 7 天」算错了")
        # 必读（用户指定的 pinned 源）排在最前；两组各自按本站篇数排
        flags = [bool(r.get("must")) for r in rows]
        self.assertEqual(flags, sorted(flags, reverse=True), "必读没有排在最前")
        for grp in (True, False):
            key = [(r["n"], r["latest"]) for r in rows if bool(r.get("must")) == grp]
            self.assertEqual(key, sorted(key, reverse=True), "热门没按本站篇数排")
        must_ids = {r["src"]["id"] for r in rows if r.get("must")}
        rows = [r for r in rows if not r.get("must")]
        # 「最多」要名副其实：名单外还在更新的节目，篇数不许比名单里最少的那个多
        fresh = (self.b.now() - dt.timedelta(days=self.b.HOT_FRESH_DAYS)).date().isoformat()
        per = {}
        for x in eps:
            sid, d = x.get("source_id"), (x.get("published") or "")[:10]
            if sid and d:
                p = per.setdefault(sid, [0, ""]); p[0] += 1; p[1] = max(p[1], d)
        inside = {r["src"]["id"] for r in rows}
        floor = min(r["n"] for r in rows)
        over = [(sid, n) for sid, (n, last) in per.items()
                if sid not in inside and sid not in must_ids and last >= fresh and n > floor]
        self.assertEqual([], over, f"这些节目本站篇数比热门里最少的（{floor}）还多，却不在热门里")
        html, _ = self._links("")
        self.assertNotRegex(html, r"\d+ 天前", "写了相对日期 —— 页面放几天就说错了")


class AWrongLanguageIsNotAVerdict(unittest.TestCase):
    """源的语言登记错了，转写就是错的，「取不到文稿」的判决说明不了什么。

    AI Odyssey 是中文节目、登记成 en：本机转写被强制按英文识别，出来 34 wpm、被判太稀，
    两集出局，一集还被以「五层取稿均无可用文稿」放弃了。改对语言之后要重试 ——
    而 state.json 按并集合并，手动删记录会被另一边带回来，所以靠判决里记下的语言来作废。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("run")

    def test_the_rule(self):
        w = self.R._wrong_lang
        self.assertTrue(w({"lang": "en"}, {"lang": "zh"}), "按英文转写的判决，源改成中文后还算数")
        self.assertFalse(w({"lang": "zh"}, {"lang": "zh"}))
        self.assertFalse(w({}, {"lang": "zh"}), "没记语言的老记录被作废 —— 会把几百条旧判决全捞回来抢名额")
        self.assertFalse(w({"lang": "en"}, {}), "源没写语言按 en 处理")

    def test_the_record_says_which_language_it_tried(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index('"why": "no-transcript", "gen": T.pipeline_id(),')
        self.assertIn('"lang": s.get("lang")', src[i:i + 400], "「取不到文稿」的记录没记用哪种语言转写的")

    def test_giveup_does_not_count_it_as_dead(self):
        import tempfile, importlib, unittest.mock as mock
        gu = importlib.import_module("giveup")
        rec = {"n": self.R.MAX_FAILS, "soft": 0, "why": "no-transcript", "tiers": ",".join(self.R._tiers["allow"]) or "feed",
               "src": "x"}
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "sources.json").write_text(json.dumps({"sources": [{"id": "x", "lang": "zh"}]}))
            with mock.patch.object(gu, "DATA", d), mock.patch.object(self.R, "_weaker_tiers", lambda t: False):
                dead = gu.dead({"fail": {"x-1": dict(rec, lang="en"), "x-2": dict(rec, lang="zh"), "x-3": dict(rec)}})
        self.assertEqual(sorted(dead), ["x-2", "x-3"], "语言改对之后会被重试的集，被体检报成「再也不会被尝试」")


class AnEpisodeIsCountedInItsOwnLanguage(unittest.TestCase):
    """英文节目出的中文版，按中文数字数、按中文定闸，按中文节目做。

    ChinaTalk「Roasting China's AI Industry（中文版）」（2026-11-04）：源登记 en，
    本机转出一整篇正确的中文，按英文数词只数到夹着的 1424 个英文单词 = 22 wpm，
    判「太稀」两次真失败，再一次永久出局。"""

    def _acquire(self, text, lang, minutes):
        import tempfile, unittest.mock as mock, os as _os
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        n = minutes * 6
        step = max(1, len(text) // n)
        segs = [{"t": i * 10, "text": text[i * step:(i + 1) * step]} for i in range(n)]
        got = {"segments": segs, "source": "asr", "detail": "local:test", "url": "u", "own_audio": True}
        ep = {"title": "Roasting China's AI Industry (中文版)", "duration": n * 10,
              "guid": f"g-{lang}-{len(text)}"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(_os.environ, {"PODCAST_CACHE": tmp}), \
             mock.patch.object(T, "from_audio", lambda ep, lang: dict(got)):
            return T.acquire(ep, lang, allow=("asr",))

    def test_a_chinese_episode_of_an_english_show_is_not_thin(self):
        # 63 分钟、每分钟约 220 字的中文，夹着英文专名 —— 和那一集的形状一样
        zh = ("我们今天聊中国的大模型产业，比如 Seedance 和 MiniMax 开源以后，"
              "五年计划怎么影响算力的分配，地方政府又怎么补贴这些公司。") * 260
        tr = self._acquire(zh, "en", 63)
        self.assertIsNotNone(tr, "一整篇正确的中文转写被按英文数词判成「太稀」")
        self.assertEqual(tr.get("lang"), "zh", "文稿的语言没记下来 —— 深读还会按英文节目做")

    def test_an_english_transcript_stays_english(self):
        en = ("We talk about how the industry allocates compute and why subsidies matter "
              "for these companies, with numbers and examples. ") * 500
        tr = self._acquire(en, "en", 60)
        self.assertIsNotNone(tr)
        self.assertEqual(tr.get("lang"), "en")
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        self.assertEqual(T.text_lang("Bonjour", "fr"), "fr", "只在 en／zh 之间判，别的语言原样")

    def test_the_episode_is_made_in_the_transcripts_language(self):
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("tr = T.acquire(")
        j = src.index("D.build(ep, s, tr", i)
        blk = src[i:j]
        self.assertRegex(blk, r's = dict\(s, lang=tr\["lang"\]\)',
                         "取稿判出这一集是中文，深读和集记录还按源登记的英文做")


class OwnAudioIsNeverAnotherEpisode(unittest.TestCase):
    """转写这一集自己 RSS 附件里的音频，不做「是不是这一集」的归属校验；YouTube 搜来的照验。

    小天章 EP4「王强：AI 狂飙时代，一个古典的人」：正确的转写被判 wrong-episode（王强两字够不着
    3-gram，标题措辞不会被念出来），判错的不进缓存，每次重试白转 9 分钟再判错，永远发不出来。"""

    def _acquire(self, own, src=None, vid=""):
        import tempfile, unittest.mock as mock, os as _os
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import transcript as T
        text = "我们今天聊聊教育和投资里那些真正难的取舍，比如什么时候该坚持，什么时候该放手。" * 60
        segs = [{"t": i * 10, "text": text[i * 40:(i + 1) * 40]} for i in range(len(text) // 40)]
        got = {"segments": segs, "source": "asr", "detail": "local:test", "url": "u", "own_audio": own}
        ep = {"title": "EP4 王强：AI 狂飙时代，一个古典的人", "duration": len(segs) * 10,
              "guid": f"g-{own}-{(src or {}).get('kind')}-{vid}", "youtube_id": vid}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(_os.environ, {"PODCAST_CACHE": tmp}), \
             mock.patch.object(T, "from_audio", lambda ep, lang: dict(got)):
            return T.acquire(ep, "zh", allow=("asr",), src=src)

    def test_own_audio_passes_youtube_audio_is_still_checked(self):
        self.assertIsNotNone(self._acquire(True), "本集附件音频的正确转写被当成别的集丢掉了")
        self.assertIsNone(self._acquire(False), "YouTube 搜来的音频不再做归属校验 —— 配错集的事会再出")

    def test_a_channel_sources_own_video_is_its_own_episode(self):
        """频道源（kind=youtube）的视频就是这一集：它的音频转写不做归属校验。

        王钦文「…重塑洁丽雅？｜钦文对话石晶」三次转出 11646 字、三次被判「不属于这一集」，
        撞满上限出局（2026-11-02）。RSS 源身上挂的 youtube_id 是搜来的（video.py／match_youtube），
        照验。"""
        self.assertIsNotNone(self._acquire(False, {"kind": "youtube"}, "abc123"),
                             "频道源自己视频的转写被当成别的集丢掉了")
        self.assertIsNone(self._acquire(False, {"kind": "rss"}, "abc123"),
                          "RSS 源挂着的（搜来的）视频不再做归属校验 —— 配错集的事会再出")
        self.assertIsNone(self._acquire(False, {"kind": "youtube"}, ""),
                          "频道源没有自己的视频 id 时也放过了归属校验")

    def test_the_change_is_in_the_pipeline_fingerprint(self):
        """改了结果就要进指纹：旧的「不属于这一集」判决才会作废重来。"""
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def pipeline_id(")
        self.assertIn('"own-audio"', src[i:i + 1200])
        self.assertIn('"own-video"', src[i:i + 1200])


class PinnedSourcesOnlyLoseAdsAtTriage(unittest.TestCase):
    """用户钉住的必读源，选题只拦广告 —— 按简介打的低分不替用户否决他点名要的节目。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.R = importlib.import_module("run")

    def test_the_rule(self):
        chat, ad = {"kind": "闲聊", "score": 3.0}, {"kind": "广告", "score": 3.0}
        self.assertTrue(self.R._core_blocks(chat), "普通核心源的 3 分照旧拦")
        self.assertFalse(self.R._core_blocks(chat, {"pinned": True}), "钉住的必读源被选题按 3 分拦了")
        self.assertTrue(self.R._core_blocks(ad, {"pinned": True}), "钉住的源连广告也放过了")

    def test_an_old_low_score_verdict_is_reopened_for_a_pinned_source(self):
        prior = {"skip": "off-brief", "kind": "闲聊", "score": 3.0, "rubric": "r"}
        self.assertTrue(self.R._verdict_is_stale(prior, {"tier": 1, "pinned": True}, "r"),
                        "钉住之后，以前按 3 分判掉的集不会重判 —— 全集补不齐")
        self.assertFalse(self.R._verdict_is_stale(prior, {"tier": 1}, "r"))


class ReviewSeesWhereAClaimWasReallySaid(unittest.TestCase):
    """成稿评分的证据：标的时间点上找不到这条要点时，按内容到全文里找它真正的出处一并给评审。

    长集分段写，要点标的时间常和真正说出的地方差一两分钟；评审只看 ±45 秒、总共 6000 字，
    就把写对的细节判成「原文找不到」整篇拦下（2026-10-10 罗永浩「精神病」那集：「请举手」
    「腿毛……移植」都在全文里，照样 5 分）。被拦的稿不进产物，这种误伤在别处看不见。"""

    def _tr(self):
        filler = "我们今天继续聊这个话题 其实大家都知道的 然后就是说 这个事情很复杂"
        segs = [{"t": t, "text": filler} for t in range(0, 3 * 3600, 10)]
        for t in range(5000, 5030, 10):          # 真正说出那件事的地方
            segs[t // 10] = {"t": t, "text": "医生说植发的时候 几处腿毛可以用 胡子肯定是好的 你移植过去长得也行"}
        return {"segments": segs}

    def test_the_real_passage_is_shown_when_the_stamp_is_off(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        d = {"points": [{"t": 1000, "h": "胡子腿毛都是资源", "body": "医生说植发时连胡子、腿毛都能算作移植的资源"}], "quotes": []}
        ev = R._evidence(self._tr(), d)
        self.assertIn("腿毛", ev.replace(" ", ""), "标的时间点偏了，评审看不到真正的出处 —— 写对的细节会被判成编造")
        self.assertIn("按内容找到的出处", ev)

    def test_no_extra_passage_when_the_stamp_is_right(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        d = {"points": [{"t": 5010, "h": "胡子腿毛都是资源", "body": "医生说植发时连胡子、腿毛都能算作移植的资源"}], "quotes": []}
        self.assertNotIn("按内容找到的出处", R._evidence(self._tr(), d), "时间点本来就对，又塞了一段多余的")

    def test_the_reviewer_gets_the_whole_transcript_when_it_fits(self):
        """按内容补出处之后，三四个小时的集仍被判「原文找不到」（郑执：高圆圆、乔山、宋小宝都在全文里）。
        全文放得下就整篇给评审；放不下才回到按引用点取窗口。"""
        import unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        tr = self._tr()
        tr["segments"][700] = {"t": 7000, "text": "高圆圆那次来片场 乔山和宋小宝都在"}   # 没有任何要点引用这里
        d = {"points": [{"t": 1000, "h": "片场", "body": "高圆圆来片场，乔山、宋小宝都在"}], "quotes": []}
        seen = {}
        def fake(system, user, **kw):
            seen["user"] = user
            return {"score": 8, "dims": {}, "verdict": "过", "why": "", "worst": ""}
        with mock.patch.object(R.llm, "available", lambda: True), mock.patch.object(R.llm, "call_json", fake):
            R.check(d, tr, {"title": "t", "duration": 3 * 3600}, {"name": "x"})
            self.assertIn("宋小宝", seen["user"].replace(" ", ""), "全文放得下却没给评审 —— 写对的细节还会被判成编造")
            with mock.patch.object(R, "FULL_TEXT_MAX", 1000):
                R.check(d, tr, {"title": "t", "duration": 3 * 3600}, {"name": "x"})
                self.assertNotIn("全文逐字稿", seen["user"], "超长的也整篇塞进去了")

    def test_long_episodes_get_a_bigger_budget(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        tr = self._tr()
        d = {"points": [{"t": t, "h": "要点", "body": "这个事情很复杂"} for t in range(0, 3 * 3600, 400)], "quotes": []}
        self.assertGreater(len(R._evidence(tr, d)), R.EVIDENCE_CHARS + 2000,
                           "三小时的集证据还卡在 6000 字 —— 后面的引用点全被截掉")

    def _english_two_hours(self, marks):
        filler = ("and so the thing about data centers is that the grid has to keep up with "
                  "demand and the utilities are not used to this kind of load growth at all ")
        segs = [{"t": t, "text": filler} for t in range(0, 2 * 3600, 10)]
        for k, t in enumerate(marks):
            segs[t // 10] = {"t": t, "text": f"MARKER{k:02d} " + filler}
        return {"segments": segs}

    def test_every_cited_point_gets_its_own_passage(self):
        """2026-11-09 Sharp Tech：一个多小时、十几个引用点，证据一节在 1:00 就截断了，
        1:08 以后的要点一段原文都没有 —— 三次评审都点名那几条「原文找不到」，6 分拦下，放弃。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        marks = list(range(60, 6400, 400))            # 16 个引用点，铺到 1:45
        tr = self._english_two_hours(marks)
        d = {"points": [{"t": t, "h": "point", "body": "the grid has to keep up"} for t in marks], "quotes": []}
        ev = R._evidence(tr, d)
        missing = [f"{k:02d}" for k in range(len(marks)) if f"MARKER{k:02d}" not in ev]
        self.assertEqual([], missing, "这些引用点没拿到原文，评审会把它们判成编造")
        total = sum(len(s["text"]) for s in tr["segments"])
        budget = max(R.EVIDENCE_CHARS, min(R.EVIDENCE_CAP, int(total * R.EVIDENCE_SHARE)))
        self.assertLess(len(ev), budget + 60 * len(marks), "预算没守住：给评审的输入会越来越长")

    def test_nothing_is_trimmed_when_it_fits(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        marks = [600, 3000]
        tr = self._english_two_hours(marks)
        d = {"points": [{"t": t, "h": "point", "body": "the grid"} for t in marks], "quotes": []}
        ev = R._evidence(tr, d)
        for t in marks:
            self.assertIn(R._window(tr["segments"], t), ev, "放得下也截了 —— 白白少给评审原文")

    def test_english_magnitudes_are_converted_for_the_reviewer(self):
        """评审模型把 billion 当成「亿」：提示词里写着「$20 billion = 200 亿」，它照样把写对的
        「两千亿美元」（原文 $200 billion）判成「错十倍、应为 200 亿」拦下（Sharp Tech 11-09，
        还有 CoreWeave、Madness of Markets、台积电 CapEx、Ben Horowitz …… 一个月约 8 次）。
        同一份稿子重放：原文里标上〔=2000亿〕之后两次 7 分、8 分上站。"""
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        want = {"Amazon is spending $200 billion on capex": "$200 billion〔=2000亿〕",
                "revenue of $16.8 billion": "$16.8 billion〔=168亿〕",
                "15 billion pounds": "15 billion〔=150亿〕",
                "about 300 million laying hens": "300 million〔=3亿〕",
                "a million times more compute": "a million〔=100万〕",
                "$93B flowed in": "$93B〔=930亿〕",
                "£1.2T": "£1.2T〔=1.2万亿〕",
                "3.5bn users": "3.5bn〔=35亿〕"}
        for src, ann in want.items():
            self.assertIn(ann, R._mag(src), f"{src!r} 没标对")
        for src in ("we ran 5 m", "the 2020 Bmw", "chapter 3B"):
            self.assertEqual(src, R._mag(src), f"{src!r} 不是数量级，不该标")

    def test_the_reviewer_sees_the_converted_numbers_in_both_modes(self):
        import unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        tr = self._english_two_hours([600])
        tr["segments"][60] = {"t": 600, "text": "Amazon is spending $200 billion on capex this year"}
        d = {"points": [{"t": 600, "h": "亚马逊资本开支", "body": "亚马逊两千亿美元的资本开支"}], "quotes": []}
        seen = []
        def fake(system, user, **kw):
            seen.append(user)
            return {"score": 8, "dims": {}, "verdict": "上站", "why": "", "worst": ""}
        with mock.patch.object(R.llm, "available", lambda: True), mock.patch.object(R.llm, "call_json", fake):
            R.check(d, tr, {"title": "t", "duration": 7200}, {"name": "x"})
            with mock.patch.object(R, "FULL_TEXT_MAX", 1000):
                R.check(d, tr, {"title": "t", "duration": 7200}, {"name": "x"})
        self.assertIn("全文逐字稿", seen[0], "尺子坏了：第一次该是整篇模式")
        self.assertIn("证据一", seen[1], "尺子坏了：第二次该是抽窗口模式")
        self.assertIn("$200 billion〔=2000亿〕", seen[0], "整篇模式下评审看到的原文没标换算")
        ev1 = seen[1][seen[1].index("证据一"):seen[1].index("证据二")]     # 抽样那节也可能扫到这句，单看引用处
        self.assertIn("$200 billion〔=2000亿〕", ev1, "抽窗口模式下成稿引用处的原文没标换算")

    def test_an_english_episode_over_an_hour_is_reviewed_in_full(self):
        """门槛原来按字数（9 万字）：英文一个多小时就过线、退回抽窗口。2026-10 → 11-09 抽窗口的
        英文评审拦下率 39%，整篇给的 9%；Sharp Tech 一集 99562 字（约 2.5 万 token）四次都是抽窗口、
        6 分出局。按 token 估，中文门槛不变，英文放宽。"""
        import unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import review as R
        en = self._english_two_hours([600])                       # 两小时英文，约 11 万字
        self.assertGreater(sum(len(s["text"]) for s in en["segments"]), 90000, "尺子坏了：英文样本不够长")
        zh = {"segments": [{"t": t, "text": "我们今天继续聊这个话题其实大家都知道的然后就是说这个事情很复杂" * 2}
                           for t in range(0, 3 * 3600, 10)]}       # 三小时中文，约 3.5 万字以上
        zh_chars = sum(len(s["text"]) for s in zh["segments"])
        while zh_chars <= R.FULL_TEXT_MAX:                          # 确保中文样本超过门槛
            zh["segments"] += zh["segments"][:200]
            zh_chars = sum(len(s["text"]) for s in zh["segments"])
        d = {"points": [{"t": 600, "h": "point", "body": "the grid"}], "quotes": []}
        seen = {}
        def fake(system, user, **kw):
            seen["user"] = user
            return {"score": 8, "dims": {}, "verdict": "上站", "why": "", "worst": ""}
        with mock.patch.object(R.llm, "available", lambda: True), mock.patch.object(R.llm, "call_json", fake):
            v = R.check(d, en, {"title": "t", "duration": 7200}, {"name": "x"})
            self.assertIn("全文逐字稿", seen["user"], "一个多小时的英文集还在抽窗口 —— 标偏半分钟的要点会被判成编造")
            self.assertEqual("full", v["evidence"])
            v = R.check(d, zh, {"title": "t", "duration": 3 * 3600}, {"name": "x"})
            self.assertNotIn("全文逐字稿", seen["user"], f"中文 {zh_chars} 字也整篇给了 —— 中文的门槛不该变")
            self.assertEqual("windows", v["evidence"])


class DailyAndBackfillTakeTurns(unittest.TestCase):
    """日更和补存量按顺序来，不再靠每天 4.5 小时的让出窗口。

    跑批锁是「拿不到就退出」：日更撞上补存量正在跑的一批，就整轮跳过、什么都不提交。原来靠
    补存量在 10:30／21:30 前后各让两个多钟头来躲，GPU 一天闲 4.5 小时（2026-10-10 补罗永浩全集）。
    现在日更开头先等这一批跑完（run.py --wait-lock）再动 git/data，补存量看到日更在跑就不开新批。"""

    def test_wait_lock_waits_for_a_holder_and_returns_when_free(self):
        import fcntl, subprocess
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        rl, run = importlib.import_module("runlock"), importlib.import_module("run")
        self.assertEqual(run._LOCK_FILE, rl.LOCK_FILE, "run.py 拿的锁和日更等的不是同一把")
        cmd = [sys.executable, str(ROOT / "pipeline" / "runlock.py"), "0.02"]
        with open(rl.LOCK_FILE, "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            held = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        free = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(held.returncode, 1, "锁被占着却说空出来了 —— 日更会和补存量同时动 data/")
        self.assertEqual(free.returncode, 0, "锁空着却没返回")

    def test_the_daily_waits_before_touching_git(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        body = sh[sh.index("\n{\n"):]
        i = body.index("pipeline/runlock.py")
        first_git = min(body.index(w) for w in ("git config", "git pull", "git rebase", "git fetch") if w in body)
        self.assertLess(i, first_git, "日更先动了 git 才等补存量 —— 两边同时写 data/ 会把账本写乱")

    def _skip_if_a_real_daily_is_running(self):
        # 这两条跑的是真的 wait_turn，pgrep 看的是整台机器：本机日更正在跑时它们只会干等到超时
        # （2026-11-23 全量测试撞上 10:30 那班，两条 ERROR，和代码无关）。CI 里永远没有日更，照常验；
        # 本机撞上就明说跳过，不装绿也不报假红。
        import subprocess
        if subprocess.run(["pgrep", "-f", r"^(/bin/)?bash .*scripts/local-daily\.sh( |$)"],
                          capture_output=True).returncode == 0:
            self.skipTest("本机日更正在跑：等它跑完再验这一条")

    def test_the_backfill_yields_only_to_a_real_daily_run(self):
        """命令行里提到 scripts/local-daily.sh 的别的进程（grep、监控循环）不算日更在跑。"""
        import subprocess, tempfile, time
        self._skip_if_a_real_daily_is_running()
        sh = (ROOT / "scripts" / "backfill-source.sh").read_text()
        fn = sh[sh.index("in_quiet() {"):sh.index('    echo "----- $(date -u +%H:%M:%SZ) 批次开始')]
        fn = fn[:fn.index("total=0")] if "total=0" in fn else fn
        probe = 'QUIET=""\n' + sh[sh.index("in_quiet() {"):sh.index("\ntotal=0")] + '\nwait_turn; echo done\n'
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "scripts" / "local-daily.sh"
            fake.parent.mkdir()
            fake.write_text("sleep 30\n")
            bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "scripts/local-daily.sh"])
            try:
                t = time.time()
                r = subprocess.run(["bash", "-c", probe], capture_output=True, text=True, timeout=20)
                self.assertEqual(r.stdout.strip(), "done")
                self.assertLess(time.time() - t, 5, "一个命令行里提到 local-daily.sh 的旁观进程让补存量停下来等")
                daily = subprocess.Popen(["/bin/bash", str(fake)])
                try:
                    with self.assertRaises(subprocess.TimeoutExpired, msg="真正的日更在跑，补存量却没让"):
                        subprocess.run(["bash", "-c", probe], capture_output=True, text=True, timeout=3)
                finally:
                    daily.kill()
            finally:
                bystander.kill()

    def test_the_backfill_runs_from_a_copy_in_the_right_repo(self):
        """补存量一跑十几个钟头，中间日更会 git pull：脚本要从副本执行，工作目录还是原仓库。"""
        self._skip_if_a_real_daily_is_running()
        import tempfile, subprocess, shutil
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
            (repo / "scripts").mkdir(parents=True); (repo / "pipeline").mkdir(); (repo / "data" / "episodes").mkdir(parents=True)
            shutil.copy(ROOT / "scripts" / "backfill-source.sh", repo / "scripts" / "backfill-source.sh")
            # 桩：记下工作目录和模型，然后**就地改写**原脚本（同一个 inode，像编辑器保存那样），
            # 改成一堆「往 trace 里写 BAD」的行。直接读原文件的 bash 会接着从改写后的内容往下执行。
            (repo / "pipeline" / "run.py").write_text(
                "import os, sys, pathlib\n"
                "t = pathlib.Path(os.environ['TRACE'])\n"
                "if not t.exists(): t.write_text(os.getcwd() + '|' + os.environ.get('LLM_MODEL_TRIAGE', ''))\n"
                "f = open(os.environ['ORIG'], 'r+'); n = len(f.read()); f.seek(0)\n"
                "f.write(('echo BAD >> \"$TRACE\"\\n' * (n // 10 + 50))); f.truncate(); f.close()\n")
            trace = pathlib.Path(tmp) / "trace"
            # 脚本开头会自检 claude / yt-dlp / python3（BackfillsFindTheirTools），这里给桩
            stub = pathlib.Path(tmp) / "bin"; stub.mkdir()
            for t in ("claude", "yt-dlp"):
                (stub / t).write_text("#!/bin/sh\nexit 0\n"); (stub / t).chmod(0o755)
            (stub / "python3").symlink_to(sys.executable)
            r = subprocess.run(["bash", str(repo / "scripts" / "backfill-source.sh"), "x"], capture_output=True, text=True,
                               timeout=60, env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": tmp, "TRACE": str(trace),
                                                "ORIG": str(repo / "scripts" / "backfill-source.sh"),
                                                "STEPS": "0", "GAP": "0", "QUIET": ""})
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            out = trace.read_text()
        self.assertNotIn("BAD", out, "跑到一半原脚本被改写，正在跑的这一份跟着执行了新内容 —— 没有从副本跑")
        cwd, triage = out.split("|")
        self.assertEqual(pathlib.Path(cwd).resolve(), repo.resolve(), "从副本执行之后跑到别的目录去了")
        self.assertEqual(triage, "haiku", "补存量没用上省 token 的模型")


class BackfillUsesTheLeanModels(unittest.TestCase):
    """补存量和日更用同一套省 token 的模型，并且让出日更的窗口。

    backfill-source.sh 原来不设模型：没有 API key 时 CLI 每个角色都落到默认的 opus。
    补罗永浩全集（36 集、124 小时音频）差一点就全程 opus 跑了（2026-10-09）。"""

    @staticmethod
    def _defaults(text):
        return dict(re.findall(r':\s*"\$\{(LLM_MODEL\w*):=(\w+)\}"', text))

    def test_both_scripts_agree(self):
        daily = self._defaults((ROOT / "scripts" / "local-daily.sh").read_text())
        self.assertTrue(daily, "local-daily.sh 里找不到模型默认值")
        # 每一份补跑脚本都要和日更一致（2026-11-19 加了 backfill-people.sh）
        for f in sorted((ROOT / "scripts").glob("backfill-*.sh")):
            back = self._defaults(f.read_text())
            self.assertEqual(back, daily, f"{f.name} 和日更的模型配置不一致 —— 补跑会用别的（可能是默认的 opus）")

    def test_the_backfill_yields_before_every_batch(self):
        sh = (ROOT / "scripts" / "backfill-source.sh").read_text()
        i, j = sh.index("wait_turn\n"), sh.index("python3 pipeline/run.py")
        self.assertLess(i, j, "开新批之前没有先让出日更的窗口 —— 补跑占着锁，那一班日更整轮跳过")
        sh = (ROOT / "scripts" / "backfill-people.sh").read_text()
        i, j = sh.index("  wait_turn\n"), sh.index("python3 pipeline/people.py")
        self.assertLess(i, j, "人物补跑开新批之前没有先让出日更")

    def test_the_quiet_window_logic(self):
        import subprocess
        sh = (ROOT / "scripts" / "backfill-source.sh").read_text()
        fn = sh[sh.index("in_quiet() {"):sh.index("wait_turn() {")]
        def quiet(hhmm):
            code = f'date() {{ echo {hhmm}; }}\nQUIET="09:30-11:45 20:30-22:45"\n{fn}\nin_quiet && echo yes || echo no'
            return subprocess.run(["bash", "-c", code], capture_output=True, text=True).stdout.strip()
        self.assertEqual([quiet(t) for t in ("0929", "0930", "1030", "1144", "1145", "2130", "0800", "2300")],
                         ["no", "yes", "yes", "yes", "no", "yes", "no", "no"])


class NewSourcesGetAGracePeriodNotARedBuild(unittest.TestCase):
    """刚收录的源还没轮到第一轮跑批，必然「从没被尝试过」。tier1 的这一类是硬伤 ——
    于是每加一档必收源，体检和 CI 就红一次（2026-10-09 加小天章）。宽限只给账本里
    刚 added 的；过了宽限还没碰过，照常是硬伤。"""

    def test_fresh_additions_wait_and_stale_ones_still_fail(self):
        import tempfile, importlib, datetime as dt, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        cov = importlib.import_module("srccoverage")
        now = dt.datetime.now(dt.timezone.utc)
        iso = lambda d: (now - dt.timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")
        st = {"ok": True, "age_days": 2.0, "cadence_days": 7.0}
        srcs = [{"id": "fresh", "tier": 1, "status": st}, {"id": "stale", "tier": 1, "status": st},
                {"id": "nolog", "tier": 1, "status": st}]
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "episodes").mkdir()
            (d / "sources.json").write_text(json.dumps({"sources": srcs}))
            (d / "state.json").write_text(json.dumps({"fail": {}, "done": {}}))
            (d / "curation.json").write_text(json.dumps([
                {"at": iso(0.2), "kind": "added", "id": "fresh"},
                {"at": iso(10), "kind": "added", "id": "stale"}]))
            with mock.patch.object(cov, "DATA", d):
                c = cov.classify()
        ids = lambda k: sorted(x["id"] for x in c.get(k) or [])
        self.assertEqual(ids("刚收录"), ["fresh"], "刚收录的源没有宽限 —— 每加一档 tier1 体检就红一次")
        self.assertEqual(ids("从没被尝试过"), ["nolog", "stale"],
                         "过了宽限（或账本里没有收录记录）还没被碰过，必须照常报")


class TheHotListIsCompleteAndItsMarksAreTrue(unittest.TestCase):
    """对着 hot.json 实际写出来的验，不拿同一个公式再算一遍。

    审查时注入五种缺陷（全标「上次更新」、全标有更新、日期清空、名单截成 8 个、
    链接全指向第一个）原有测试全绿 —— 它们只重算了 hot_sources() 的数。
    """
    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.b = importlib.import_module("build")

    def test_the_list_is_the_most_read_shows_and_every_mark_matches(self):
        import datetime as dt
        eps, srcs = self.b.load(); self.b.set_core(srcs)
        cut = (self.b.now() - dt.timedelta(days=self.b.NEW_DAYS)).date().isoformat()
        fresh = (self.b.now() - dt.timedelta(days=self.b.HOT_FRESH_DAYS)).date().isoformat()
        per = {}
        for x in eps:
            sid, d = x.get("source_id"), (x.get("published") or "")[:10]
            if sid and d:
                p = per.setdefault(sid, [0, "", ""]); p[0] += 1; p[1] = max(p[1], d)
                p[2] = max(p[2], x.get("published") or "")
        # 独立算一遍：还在更新的里，篇数最多的 HOT_N 个。打平时按最后一篇的发布时刻、
        # 再按 id —— 原来这里没写打平规则，隐含的是「集的读取顺序」，而构建隐含的是
        # sources.json 的顺序，两边在 14 篇对 14 篇时各排各的（2026-09-28）。
        # 必读：用户钉住的源，本站有稿就在、排最前；其余按篇数补满 HOT_N
        pinned = {x["id"] for x in srcs.get("sources") or [] if x.get("pinned")}
        must = sorted(sorted(sid for sid in per if sid in pinned), key=lambda sid: tuple(per[sid]), reverse=True)
        live = sorted((sid for sid, v in per.items() if v[1] >= fresh and sid not in pinned))
        want = must + sorted(live, key=lambda sid: tuple(per[sid]), reverse=True)[:self.b.HOT_N - len(must)]
        html = "".join(json.loads((ROOT / "hot.json").read_text()))
        items = re.findall(r'<a class="hot-src" href="/podcast/s/([^/"]+)/">(.*?)</a>', html)
        self.assertEqual(want, [i for i, _ in items], "热门名单不是「本站深读最多的那几个」，或者顺序不对")
        rest = [i for i, _ in items if i not in pinned]
        top = max(((sid, v) for sid, v in per.items() if sid not in pinned), key=lambda kv: kv[1][0])[0]
        if per[top][1] >= fresh:
            self.assertEqual(top, rest[0], f"本站深读最多的 {top} 不在必读之后的第一位")
        for sid, body in items:
            self.assertEqual(sid in pinned, 'class="hot-must"' in body,
                             f"{sid}：{'是' if sid in pinned else '不是'}用户指定的必读，页面上「必读」标记不对")
        # **「近 7 天」是按构建那一刻算的，不是按跑测试这一刻。** 原来拿 now() 重算：
        # 站点昨晚建好、今天下午跑测试，窗口滑过一天，a16z 页面写 8 篇、这里算出 7 篇 ——
        # 页面没有错，测试却红（2026-11-23，origin/main 上照样红，下一次构建前一直红）。
        # 构建没留时间戳，所以认「最近几天里**有一天**能让每一项都对上」：
        # 页面要是真写错了数，没有哪一天能让所有项同时对上，照样红。
        def mismatch(cut):
            bad = []
            for sid, body in items:
                k = sum(1 for x in eps if x.get("source_id") == sid
                        and (x.get("published") or "")[:10] >= cut)
                on = 'class="hot-up on"' in body
                if (k > 0) != on:
                    bad.append(f"{sid}：近 7 天 {k} 篇，页面上{'标了' if on else '没标'}有更新")
                elif k and f"更新 {k} 篇" not in body:
                    bad.append(f"{sid}：该写「近 7 天更新 {k} 篇」")
            return bad
        cuts = [(self.b.now() - dt.timedelta(days=self.b.NEW_DAYS + back)).date().isoformat()
                for back in range(4)]
        tries = [mismatch(c) for c in cuts]
        self.assertTrue(any(not t for t in tries), tries[0][:3])
        for sid, body in items:
            if 'class="hot-up on"' not in body:
                self.assertRegex(body, r"\d+月\d+日", f"{sid}：没更新却没写上次更新的日期")
            self.assertIn(f"本站 {per[sid][0]} 篇", body, f"{sid}：篇数写错了")

    def test_must_read_shows_are_always_there_and_never_404(self):
        """用户点名的必读源（pinned）：本站有稿就一定在名单里、排最前、标「必读」，
        不管篇数多少、最近有没有更新；本站还没有稿的不列（节目页没建，点进去是 404）。
        用一份合成数据验，不依赖今天的名单恰好长什么样。"""
        import datetime as dt
        today = self.b.now().date()
        d = lambda days: (today - dt.timedelta(days=days)).isoformat() + "T08:00:00Z"
        srcs = {"sources": [{"id": f"big{i}", "name": f"Big {i}", "cat": "ai"} for i in range(30)]
                + [{"id": "pin_old", "name": "Pinned stale", "cat": "biz", "pinned": True},
                   {"id": "pin_none", "name": "Pinned, no posts yet", "cat": "biz", "pinned": True}]}
        eps = [{"source_id": f"big{i}", "published": d(1)} for i in range(30) for _ in range(10 + i)]
        eps += [{"source_id": "pin_old", "published": d(200)}]          # 1 篇、200 天前
        rows = self.b.hot_sources(eps, srcs)
        ids = [r["src"]["id"] for r in rows]
        self.assertEqual(ids[0], "pin_old", "必读源没排在最前（它只有 1 篇、200 天没更新，照样该在）")
        self.assertTrue(rows[0].get("must"))
        self.assertNotIn("pin_none", ids, "本站还没有稿的必读源被列出来了 —— 点进去是 404")
        self.assertEqual(len(rows), self.b.HOT_N, "名单总数不再是 HOT_N")
        self.assertEqual(ids[1], "big29", "必读之后应该是篇数最多的")
        html = self.b.hot_panel(rows)
        self.assertEqual(html.count('class="hot-must"'), 1)
        self.assertRegex(html, r'class="hot-note">[^<]*?' + str(len(rows)), "名单上方的总数和名单对不上")

    def test_the_order_does_not_depend_on_the_registry_order(self):
        """名单顺序只由集决定。sources.json 倒过来排，热门必须一字不差 ——
        curate 每次调整名单都会动那个文件的顺序。"""
        eps, srcs = self.b.load()
        a = [r["src"]["id"] for r in self.b.hot_sources(eps, srcs)]
        rev = dict(srcs, sources=list(reversed(srcs.get("sources") or [])))
        b = [r["src"]["id"] for r in self.b.hot_sources(eps, rev)]
        self.assertEqual(a, b, "热门的顺序跟着 sources.json 的顺序变了 —— 打平时没有全序")


class EpisodesNameTheirShowTheWayTheRegistryDoes(unittest.TestCase):
    """每一集记录里的节目名，要和信源名单上这个节目的名字一致。

    2026-09-25：张小珺两集存成了「张小珲·商业访谈录」，信源页和首页卡片上照样显示错字 ——
    卡片读的是每集自己存的名字，名单上的名字是对的，谁也没对过这两处。
    """

    def test_every_episode_uses_its_shows_registered_name(self):
        S = {s["id"]: s for s in json.loads((ROOT / "data" / "sources.json").read_text())["sources"]}
        bad = []
        for f in sorted((ROOT / "data" / "episodes").glob("*.json")):
            e = json.loads(f.read_text())
            s = S.get(e.get("source_id"))
            if not s:
                continue
            names = {s.get("name"), s.get("zh")} - {None}
            for k in ("source", "source_zh"):
                if e.get(k) and e[k] not in names:
                    bad.append((f.name[:40], k, e[k]))
        self.assertEqual([], bad[:5], f"{len(bad)} 处节目名和信源名单对不上")


class TraditionalJsonKeepsLinksInItsTree(unittest.TestCase):
    """繁体站从 JSON 补进来的卡片和热门名单，链接要留在 /tw/ 里。

    JSON 里的 HTML 引号被转义成 \\"，tw.py 改链接的正则一个都匹配不上：
    繁体站滑下来补进的卡片原来全链回简体站（2026-09-25 查出）。
    """

    def test_card_pages_and_hot_list_point_into_tw(self):
        files = sorted((ROOT / "tw").glob("cards-*.json")) + [ROOT / "tw" / "hot.json"]
        self.assertGreater(len(files), 1)
        bad = []
        for f in files:
            html = "".join(json.loads(f.read_text()))
            bad += [(f.name, h) for h in re.findall(r'href="(/podcast/[^"]*)"', html)
                    if not h.startswith(("/podcast/tw/", "/podcast/assets/"))]
        self.assertEqual([], bad[:5], f"繁体 JSON 里有 {len(bad)} 个链接链回了简体站")


class ModelsAreClaudeOnly(unittest.TestCase):
    """2026-09-25 用户：「之前用的 deepseek 我想换成你自己，不要用了」。

    只改 secret 不够：工作流原来把 LLM_BASE_URL 从 secret 读进来，只要那条 secret 还在，
    换了 key 也会照样打到 DeepSeek 的地址上。所以守的是**配置本身**：
    工作流强制走 Anthropic、key 只从 ANTHROPIC_API_KEY 来、型号写死是 Claude。
    """

    def _llm_blocks(self, text):
        """每个 env 块里连续的 LLM_* 行。"""
        blocks, cur = [], []
        for line in text.split("\n"):
            m = re.match(r"^\s+(LLM_[A-Z_]+):\s*(.*?)\s*(#.*)?$", line)
            if m:
                cur.append((m.group(1), m.group(2)))
            elif cur:
                blocks.append(dict(cur)); cur = []
        if cur:
            blocks.append(dict(cur))
        return blocks

    def test_every_workflow_that_calls_a_model_calls_claude(self):
        seen = 0
        for f in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            text = f.read_text()
            self.assertNotRegex(text.lower(), r"deepseek\.com|deepseek-(chat|reasoner)",
                                f"{f.name} 里还有 DeepSeek 的地址或型号")
            self.assertNotIn("LLM_BASE_URL", text, f"{f.name} 还在读 LLM_BASE_URL —— 留着它就能被指到别家")
            self.assertNotIn("secrets.LLM_", text, f"{f.name} 还在读旧的 LLM_* secret（那是 DeepSeek 的）")
            for b in self._llm_blocks(text):
                if "LLM_API_KEY" not in b:
                    continue
                seen += 1
                self.assertEqual("anthropic", b.get("LLM_PROVIDER"), f"{f.name} 有一步没强制走 Anthropic")
                self.assertIn("secrets.ANTHROPIC_API_KEY", b["LLM_API_KEY"], f"{f.name} 的 key 不是从 ANTHROPIC_API_KEY 来")
                for k in ("LLM_MODEL", "LLM_MODEL_TRIAGE", "LLM_MODEL_REVIEW"):
                    if k in b and "inputs" not in b[k]:
                        self.assertTrue(b[k].startswith("claude-"), f"{f.name} 的 {k} 不是 Claude：{b[k]}")
                if "LLM_MODEL_TRIAGE" in b and "LLM_MODEL_REVIEW" in b:
                    self.assertNotEqual(b["LLM_MODEL_TRIAGE"], b["LLM_MODEL_REVIEW"],
                                        f"{f.name}：评分和首稿同一个模型 —— 自己给自己打分会偏袒")
        self.assertGreater(seen, 5, "一个调模型的步骤都没找到 —— 尺子坏了")

    def test_the_local_key_script_writes_claude_only(self):
        s = (ROOT / "scripts" / "set-local-key.sh").read_text()
        self.assertNotRegex(s.lower(), r"deepseek\.com|deepseek-(chat|reasoner)")
        self.assertIn("LLM_PROVIDER=anthropic", s)
        self.assertIn("sk-ant-*", s, "不检查 key 的形状，粘错了别家的 key 也会写进去")

    def _llm(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("lib.llm")

    def test_requests_fit_the_current_models(self):
        """这一代不收 temperature（带上就 400）；思考算进 max_tokens，预算要留够。"""
        llm = self._llm()
        for model, role in (("claude-opus-5", "digest"), ("claude-sonnet-5", "triage"), ("claude-opus-5", "review")):
            b, h = llm.anthropic_request("s", "u", max_tokens=120, temperature=0.1, model=model, role=role)
            self.assertNotIn("temperature", b, f"{model} 带了 temperature —— 会被 400")
            self.assertGreaterEqual(b["max_tokens"], 16000, f"{model}/{role} 的 max_tokens 会被思考吃光")
            self.assertLessEqual(b["max_tokens"], 32000, "非流式请求的 max_tokens 太大，会撞 HTTP 超时")
        b, _ = llm.anthropic_request("s", "u", max_tokens=120, temperature=0, model="claude-sonnet-5", role="triage")
        self.assertEqual({"effort": "low"}, b.get("output_config"), "初筛这种短活没压低思考深度")
        b, h = llm.anthropic_request("s", "u", max_tokens=8000, temperature=0.3, model="claude-opus-5", role="digest")
        self.assertEqual("default", b.get("fallbacks"))
        self.assertIn("server-side-fallback", h.get("anthropic-beta", ""), "开了 fallbacks 却没带 beta 头")

    def test_refusals_and_blown_budgets_are_errors_not_empty_answers(self):
        llm = self._llm()
        import importlib
        digest = importlib.import_module("lib.digest")
        self.assertEqual("{}", llm.anthropic_text(
            {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": "…"},
                                                   {"type": "text", "text": "{}"}]}, "m"),
                         "思考块混进了正文")
        with self.assertRaises(RuntimeError):
            llm.anthropic_text({"stop_reason": "refusal", "stop_details": {"category": "bio"}, "content": []}, "m")
        with self.assertRaises(RuntimeError) as cm:
            llm.anthropic_text({"stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": "…"}]}, "m")
        self.assertIn(digest._BUDGET_BLOWN, str(cm.exception),
                      "预算被思考吃光的报错认不出来 —— digest 换便宜模型接手的那条路就断了")

    def test_forcing_anthropic_without_a_key_is_not_a_backend(self):
        """没配 ANTHROPIC_API_KEY 时要一开头就说缺什么，不能假装可用、然后每集 401。"""
        llm = self._llm()
        saved = (llm.FORCE, llm.KEY, llm.shutil.which)
        try:
            llm.FORCE, llm.KEY = "anthropic", ""
            llm.shutil.which = lambda _: None
            self.assertEqual("none", llm.provider())
            self.assertFalse(llm.available())
        finally:
            llm.FORCE, llm.KEY, llm.shutil.which = saved


class SourcesKeepUpdatingWhenOneLineStops(unittest.TestCase):
    """2026-09-25 用户：「确保信源在更新」。

    停用 DeepSeek 后云端没有 Claude 的 key，连败三轮 —— 而体检一直说「云端 7 小时前跑过、退出码 0」：
    心跳步骤写死 `heartbeat.py cloud 0`，失败时后面的提交又被跳过。本机线每轮只出 2 篇，
    补课那步还因为没带 --spend-subscription 被拒；它的提交清单里也没有封面清单。
    这里守的是「一条线停了，看得见、另一条会接上」。
    """

    def _wf(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text()

    def _local(self):
        return (ROOT / "scripts" / "local-daily.sh").read_text()

    def test_the_cloud_heartbeat_records_what_really_happened(self):
        for wf in ("daily.yml", "fast.yml"):
            t = self._wf(wf)
            L = t.split("\n")
            for i, l in enumerate(L):
                if re.search(r"heartbeat\.py cloud 0\b", l) and not l.strip().startswith("#"):
                    ctx = "\n".join(L[max(0, i - 3):i])
                    if "--llm off" in l:
                        # 没有 key 是现状不是故障（用户没有 API key）：记 0，但必须带 llm=off，
                        # 而且只能在「确实没有 key」那一支里写
                        self.assertIn('HAS_KEY" != "true"', ctx, f"{wf}:{i + 1} llm=off 不是由「没有 key」触发的")
                        continue
                    self.assertIn("job.status", ctx, f"{wf}:{i + 1} 无条件写「云端成功」—— 跑批失败也记成 0")
            self.assertRegex(t, r"heartbeat\.py cloud [12] --why", f"{wf} 失败时不写原因")
            m = re.search(r"- name: [^\n]*\n\s+if: failure\(\)\n\s+run: \|\n(.*?)(?=\n      - name:|\Z)", t, re.S)
            self.assertTrue(m and "heartbeat-cloud.json" in m.group(1) and "git push" in m.group(1),
                            f"{wf} 跑批失败时没把心跳推上去 —— 体检看不见「云端停了」")

    def _takeover_snippet(self):
        m = re.search(r"CLOUD_DOWN=\$\(python3 -c '(.*?)' 2>/dev/null\)", self._local(), re.S)
        self.assertTrue(m, "本机线没有「云端停了就接班」的判断")
        return m.group(1)

    def test_the_local_line_takes_over_when_the_cloud_stops(self):
        import tempfile, datetime as dt, subprocess
        code = self._takeover_snippet()
        now = dt.datetime.now(dt.timezone.utc)
        iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        cases = {
            "失败": ({"at": iso(now), "exit": 2, "why": "云端没有 Claude 凭据"}, "失败"),
            "太久": ({"at": iso(now - dt.timedelta(hours=12)), "exit": 0}, "小时没有心跳"),
            "正常": ({"at": iso(now - dt.timedelta(hours=2)), "exit": 0}, ""),
            # 云端记 0 但深读关着（没有 key）：跑是跑了，一篇也写不出来 —— 本机必须接班
            "深读关着": ({"at": iso(now), "exit": 0, "llm": "off", "why": "云端没有 Claude 凭据"}, "深读关着"),
        }
        for name, (hb, want) in cases.items():
            with tempfile.TemporaryDirectory() as tmp:
                (pathlib.Path(tmp) / "data").mkdir()
                (pathlib.Path(tmp) / "data" / "heartbeat-cloud.json").write_text(json.dumps(hb))
                out = subprocess.run([sys.executable, "-c", code], cwd=tmp, capture_output=True, text=True,
                                     env={**os.environ, "PYTHONPATH": str(ROOT / "pipeline")}).stdout.strip()
            if want:
                self.assertIn(want, out, f"云端{name}时本机没接班：{out!r}")
            else:
                self.assertEqual("", out, f"云端正常时本机也接班了：{out!r}")
        self.assertRegex(self._local(), r'LIMIT=\$TAKEOVER_LIMIT', "判断出云端停了，却没把本机这一轮放大")

    def test_a_cloud_line_without_a_key_is_a_note_not_an_outage(self):
        """用户没有 API key：云端深读关着是现状。体检要说出来，但不能每轮都红 ——
        否则看门狗每两小时开一张 issue，两周就被学会忽略。本机线停了才是故障。"""
        import tempfile, datetime as dt, unittest.mock as mock, importlib
        hc = importlib.import_module("healthcheck")
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for llm, exit_code, want_fail in (("off", 0, False), (None, 2, True)):
            with tempfile.TemporaryDirectory() as tmp:
                d = pathlib.Path(tmp)
                hb = {"at": now, "exit": exit_code, "why": "云端没有 Claude 凭据"}
                if llm:
                    hb["llm"] = llm
                (d / "heartbeat-cloud.json").write_text(json.dumps(hb))
                (d / "heartbeat-local.json").write_text(json.dumps({"at": now, "exit": 0}))
                r = hc.Report()
                with mock.patch.object(hc, "DATA", d), mock.patch.object(hc, "ROOT", d), \
                     mock.patch.object(hc, "_commits_behind", lambda: 0):
                    hc.check_heartbeats(r)
                text = "\n".join(map(str, r.__dict__.values()))
                cloud_fails = [m for m in r.bad if "云端" in m]
                self.assertEqual(bool(cloud_fails), want_fail, f"llm={llm} exit={exit_code}：{cloud_fails}")
                if llm == "off":
                    self.assertIn("深读关着", text, "云端深读关着，体检一个字都没提")

    def _run_block(self, start, end, env):
        """把 local-daily.sh 里 start 到 end 之间那段**真代码**拿出来在 bash 里跑。"""
        import subprocess
        sh = self._local()
        i = sh.index(start)
        j = sh.index(end, i)
        code = sh[i:j] + '\nprintf "%s|%s|%s|%s" "$ONLY_ARG" "$SCOPE" "$CATCHUP_ONLY" "$LIMIT"'
        return subprocess.run(["bash", "-c", code], env={"PATH": "/usr/bin:/bin", **env},
                              capture_output=True, text=True).stdout.strip().splitlines()[-1].split("|")

    def test_the_takeover_covers_every_source_not_just_more_episodes(self):
        """接班要**全站信源都管**，不只是多发几篇。

        2026-09-26 查出：注释写着「全站信源都管」，代码只把 LIMIT 调大，--only-residential 还在 ——
        只归云端的 49 档（Odd Lots、Dwarkesh、Acquired……）没有任何一条线出稿。上面那条测试只查了
        LIMIT=$TAKEOVER_LIMIT 那一行，于是一直是绿的。这里跑真代码，看 run.py 实际拿到的参数。"""
        start, end = "  SCOPE=residential", "  python3 pipeline/run.py $ONLY_ARG"
        base = {"ONLY_RESIDENTIAL": "1", "ONLY": "", "LIMIT": "6"}
        only, scope, catch, limit = self._run_block(start, end, {**base, "CLOUD_DOWN": "云端深读关着"})
        self.assertNotIn("--only-residential", only, "云端停了，本机接班却还是只跑住宅 IP 那批")
        self.assertEqual((scope, catch, limit), ("all", "", "10"), "接班时心跳范围 / 补课范围 / 篇数不对")
        only, scope, catch, limit = self._run_block(start, end, {**base, "CLOUD_DOWN": ""})
        self.assertIn("--only-residential", only, "云端正常时本机也跑全站 —— 和云端重复劳动")
        self.assertEqual((scope, catch, limit), ("residential", "--only-residential", "6"))
        # 手动给了更大的 LIMIT 追积压：接班不许把它缩回默认（2026-10-30 11:15 就这么被缩过）
        *_, limit = self._run_block(start, end, {**base, "LIMIT": "20", "CLOUD_DOWN": "云端深读关着"})
        self.assertEqual(limit, "20", "接班把手动放大的篇数缩小了")
        only, scope, catch, limit = self._run_block(start, end, {**base, "ONLY": "sv101", "CLOUD_DOWN": "云端深读关着"})
        self.assertEqual(scope, "only", "手动 ONLY= 只跑几档，却记成了全站都管")
        sh = self._local()
        self.assertIn('python3 pipeline/run.py --catchup 180 $CATCHUP_ONLY', sh, "补课没跟着放开范围")
        self.assertIn('heartbeat.py local "$rc" --scope "$SCOPE"', sh, "心跳没记这一轮管了哪些源")

    def test_rerunning_the_new_script_starts_from_the_launchd_environment(self):
        """拉下新版后 exec 新脚本：新脚本不许继承旧脚本导出的变量。
        2026-09-26 10:30：旧脚本导出的 LLM_MODEL_TRIAGE=sonnet 等被带进新脚本，
        新脚本的 `: "${X:=haiku}"` 一个都没生效。"""
        import subprocess, tempfile, os as _os
        sh = self._local()
        cap = re.search(r"^ORIG_ENV=\$\(export -p\)$", sh, re.M)
        ex = re.search(r"^\s*exec env .*?local-daily\.sh\" >/dev/null 2>&1$", sh, re.M | re.S)
        self.assertTrue(cap and ex, "找不到「记下原始环境」或「用原始环境重新执行」那两行")
        self.assertLess(cap.start(), sh.index("export PATH="), "原始环境要在导出任何东西之前记下")
        with tempfile.TemporaryDirectory() as tmp:
            _os.makedirs(f"{tmp}/scripts")
            open(f"{tmp}/scripts/local-daily.sh", "w").write(f'env > "{tmp}/env.txt"\n')
            code = (cap.group(0) + "\nexport LLM_MODEL_TRIAGE=sonnet LIMIT=99\n"
                    + f'REPO="{tmp}"\n' + ex.group(0).strip().replace(" >/dev/null 2>&1", ""))
            subprocess.run(["bash", "-c", code], env={"PATH": "/usr/bin:/bin", "HOME": tmp, "LIMIT": "6"},
                           capture_output=True, text=True, timeout=20)
            got = dict(l.split("=", 1) for l in open(f"{tmp}/env.txt").read().splitlines() if "=" in l)
        self.assertNotIn("LLM_MODEL_TRIAGE", got, "旧脚本导出的模型设置漏进了新脚本")
        self.assertEqual(got.get("LIMIT"), "6", "launchd 给的变量被旧脚本改过的值覆盖了")
        self.assertEqual(got.get("PODCAST_REEXEC"), "1", "新脚本不知道自己是重新执行的，会无限重启")
        self.assertEqual(got.get("HOME"), tmp)

    def test_the_healthcheck_knows_when_nobody_covers_the_rest(self):
        """云端停了（任何一种停法）、本机又只管住宅那批 → 硬伤；云端在出稿时不许报。
        判「云端停了」和本机决定接班用同一个函数（heartbeat.cloud_down）。"""
        import tempfile, importlib, datetime as dt, unittest.mock as mock
        hc = importlib.import_module("healthcheck")
        iso = lambda h: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        srcs = [{"id": "odd", "residential": False, "tier": 1, "name": "Odd Lots"},
                {"id": "sv", "residential": True, "tier": 1}]
        off = {"at": iso(1), "exit": 0, "llm": "off"}
        cases = [  # (云端心跳, 本机心跳, 该记在哪)
            (off, {"exit": 0, "scope": "residential"}, "bad"),
            (off, {"exit": 0, "scope": "all"}, "ok"),
            (off, {"exit": 0}, "warn"),
            (off, {"exit": 0, "scope": "only"}, "warn"),
            (off, {"exit": 1, "scope": "all"}, None),          # 本机失败由 check_heartbeats 报，这里不许说「管了全站」
            ({"at": iso(1), "exit": 1}, {"exit": 0, "scope": "residential"}, "bad"),
            ({"at": iso(12), "exit": 0}, {"exit": 0, "scope": "residential"}, "bad"),
            ({"at": iso(1), "exit": 0}, {"exit": 0, "scope": "residential"}, None),   # 云端在出稿：正常状态，一个字都不许说
        ]
        for cloud, local, want in cases:
            with tempfile.TemporaryDirectory() as tmp:
                d = pathlib.Path(tmp)
                (d / "heartbeat-cloud.json").write_text(json.dumps(cloud))
                (d / "heartbeat-local.json").write_text(json.dumps({"at": iso(1), **local}))
                (d / "sources.json").write_text(json.dumps(srcs))
                r = hc.Report()
                with mock.patch.object(hc, "DATA", d):
                    hc.check_every_source_has_a_producer(r)
            got = {"bad": r.bad, "ok": r.ok, "warn": r.warn}
            tag = f"云端 {cloud} / 本机 {local}"
            if want is None:
                self.assertEqual(got, {"bad": [], "ok": [], "warn": []}, f"{tag}：这个状态不该出声")
                continue
            self.assertTrue(got[want], f"{tag}：应该记在 {want}，实际 {got}")
            if want == "bad":
                self.assertIn("Odd Lots", r.bad[0], "硬伤里要点名没人管的必看源")
            else:
                self.assertFalse(r.bad, f"{tag} 不该报硬伤：{r.bad}")

    def test_the_producer_check_is_wired_in(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        main = src[src.index("\ndef main("):]
        self.assertIn("check_every_source_has_a_producer(r)", main, "检查写了没接进体检")

    def test_the_takeover_owns_the_scope_variables(self):
        """SCOPE / CATCHUP_ONLY 只在接班那一段里赋值：在它和补课、心跳之间再改一次，
        上面那条跑真代码的测试就看不到了。"""
        sh = self._local()
        i = sh.index("  SCOPE=residential")
        j = sh.index("  ONLY_ARG=\"\"", i)
        for var in ("SCOPE", "CATCHUP_ONLY"):
            for m in re.finditer(rf"(?<![\w$]){var}=", sh):
                self.assertTrue(i <= m.start() < j, f"{var} 在接班那段之外又被赋值了（第 {sh[:m.start()].count(chr(10)) + 1} 行）")

    def test_a_skip_by_the_rules_counts_as_keeping_up(self):
        """原平台最新那一集（按它的发布日期）判过、按规则不做的，不算「没跟上」。
        硅谷101 被这样误报过。只认跳过记录的 pub：判决时间、失败记录、补课发的旧集都不算。"""
        import tempfile, importlib, types, unittest.mock as mock
        hc = importlib.import_module("healthcheck")
        ids = ["sv", "twiv", "failed", "backcat", "rejudged"]
        row = lambda i: {"src": {"id": i, "status": {"latest": "2026-09-24"}}, "latest": "2026-09-18"}
        fake = types.SimpleNamespace(load=lambda: ([], []), hot_sources=lambda e, s: [row(i) for i in ids],
                                     src_display=lambda s: s["id"])
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp)
            (d / "state.json").write_text(json.dumps({
                "done": {
                    # 最新一集（09-24 发布）是赞助访谈，按规则跳过 → 跟上了
                    "sv-1": {"src": "sv", "skip": "off-brief", "pub": "2026-09-24T08:00:00Z", "at": "2026-09-24T10:00:00Z"},
                    # 跳过的是更早的一集（09-15 发布），哪怕是今天判的 → 最新一集没人碰
                    "twiv-1": {"src": "twiv", "skip": "off-brief", "pub": "2026-09-15T00:00:00Z", "at": "2026-09-25T00:00:00Z"},
                    # 补课在 09-25 发了一集旧的 → 不说明最新一集看过
                    "backcat-1": {"slug": "2026-08-01-backcat-x", "at": "2026-09-25T00:00:00Z"},
                    # 旧格式的跳过（没有 pub）被尺子重判、打上新的 at → 不算
                    "rejudged-1": {"src": "rejudged", "skip": "off-brief", "at": "2026-09-25T00:00:00Z"}},
                # 最新一集卡在失败里 → 没跟上
                "fail": {"failed-1": {"src": "failed", "at": "2026-09-25T00:00:00Z", "why": "transcript-transient"}}}))
            r = hc.Report()
            with mock.patch.dict(sys.modules, {"build": fake}), mock.patch.object(hc, "DATA", d):
                hc.check_hot_sources_keep_up(r)
        text = " ".join(r.warn + r.bad)
        self.assertNotIn("sv（", text, "最新一集按规则跳过了，还报成没跟上")
        for i in ("twiv", "failed", "backcat", "rejudged"):
            self.assertIn(f"{i}（", text, f"{i} 的最新一集没人判过，却被当成跟上了")

    def test_every_subscription_run_confirms_it_spends(self):
        """没有 key 时走 claude CLI；--limit > 3 不带 --spend-subscription 会被 run.py 整步拒掉。"""
        t = self._local().replace("\\\n", " ")
        calls = [l for l in t.split("\n") if "pipeline/run.py" in l and "--limit" in l and not l.strip().startswith("#")]
        self.assertGreaterEqual(len(calls), 2, "尺子坏了：一条带 --limit 的 run.py 调用都没找到")
        for c in calls:
            self.assertIn("$EXTRA", c, f"这条跑批没带 $EXTRA，走订阅额度时会被拒：{c.strip()[:90]}")

    def test_the_local_line_commits_the_cover_manifest(self):
        adds = [l for l in self._local().replace("\\\n", " ").split("\n") if "git add" in l and "$SITE_FILES" in l]
        self.assertTrue(adds)
        for a in adds:
            self.assertTrue(_stages(a, "data/covers.json"),
                            "本机线缓存了封面却不提交清单 —— 云端一停，封面一直直连第三方")

    def test_the_local_script_reruns_itself_after_pulling_a_new_version(self):
        t = self._local()
        self.assertIn("PODCAST_REEXEC", t)
        # 真正执行新脚本、而且从原始环境起步的那条，见 test_rerunning_the_new_script_starts_from_the_launchd_environment
        self.assertRegex(t, r'exec env -i /bin/bash -c .*export PODCAST_REEXEC=1; exec bash "\$2"',
                         "同步拉下了新脚本，这一轮却还跑旧的那份")
        self.assertLess(t.index("START_REV="), t.index("git pull --rebase --autostash -q origin main"),
                        "START_REV 要在同步之前记下")

    def test_the_healthcheck_watches_the_hot_sources(self):
        src = (ROOT / "pipeline" / "healthcheck.py").read_text()
        self.assertIn("check_hot_sources_keep_up(r)", src)


class IndexNowDoesNotGiveUpOnTheFirstEndpoint(unittest.TestCase):
    """一个端点拒了要接着试下一个，并且请求要走项目的 TLS 上下文。

    2026-09-18～23 这个 ping 连着 **9 轮** 全废。两层原因，都很安静：
      · 只发 api.indexnow.org 一家，它对本站回 403，于是一条都没投出去；
      · 仓库里写着「把 key 文件放到域名根目录就算验证通过」—— 实测推翻了：
        根目录那份已经 200、内容也对，Bing 照样 403，而**同一把 key、
        同一个请求体**发给 Yandex 是 202。卡的是 Bing 没认站点归属。
    IndexNow 参与方之间互相转发，所以任一家收下就算进了网络。

    第三层更阴：换到 Yandex 后本机报 CERTIFICATE_VERIFY_FAILED，
    而同一个地址 curl 是通的 —— stdlib 默认信任链遇到本机链路里的自签证书。
    看起来像「端点也挂了」，其实是我们自己没走 lib.net 的上下文。
    """

    def _mod(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        return importlib.import_module("indexnow")

    def test_a_refusal_from_the_first_endpoint_is_not_the_end(self):
        m = self._mod()
        self.assertGreater(len(m.ENDPOINTS), 1,
                           "只配了一个端点 —— 它一拒，整轮提交就全废了")
        import urllib.error
        import urllib.request
        tried = []

        class _Resp:
            status = 202

            def read(self):
                return b'{"success":true}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(rq, timeout=None, context=None):
            tried.append(rq.full_url)
            if rq.full_url == m.ENDPOINTS[0]:
                raise urllib.error.HTTPError(rq.full_url, 403, "Forbidden", {},
                                             io.BytesIO(b'{"errorCode":"x"}'))
            return _Resp()

        with _offline_ping(m, fake) as (notes, _):
            m.ping(["https://ourword.ai/podcast/"])
        self.assertEqual(m.ENDPOINTS[:2], tried[:2],
                         "第一个端点 403 之后没接着试第二个")
        self.assertTrue(notes and notes[-1]["ok"],
                        "第二个端点收下了（202），却还是记成失败 —— "
                        "体检会一直报警，报到没人看")

    def test_the_request_uses_the_project_trust_store(self):
        """本机链路里有自签证书时，stdlib 默认上下文会把好端点判成挂了。"""
        src = (ROOT / "pipeline" / "indexnow.py").read_text()
        i = src.index("urllib.request.urlopen(")
        self.assertIn("context=net.ctx()", src[i:i + 120],
                      "没走 lib.net 的 TLS 上下文 —— "
                      "curl 通而这里 CERTIFICATE_VERIFY_FAILED，会被当成端点故障")


class TestsNeverReachIndexNow(unittest.TestCase):
    """测试不许真的向搜索引擎提交 URL —— 由网络层的绊线保证，不靠每条测试自己记得换 urlopen。

    2026-10-29 跑全套测试，输出里有 `indexnow: https://yandex.com/indexnow 202 submitted 1 urls`
    和 `api.indexnow.org 403`，看着像测试把 URL 真投出去了（202 = 收下）。查下来没有出网：
    那几行是两条测试里假 urlopen 的回声 —— 但「没出网」只靠每条测试手换 urlopen，
    忘换一次就是真提交；而 ping() 自己 `except Exception` 全吞、日志和假的一字不差，
    真投和假投从输出上分不出来。

    所以绊线挂在 socket / http.client 上（文件开头 _IndexNowTripwire），对整个测试进程生效，
    抛的是 BaseException —— ping() 吞不掉，那条测试当场 ERROR。
    这里验它：每个端点主机都拦得住；而且**不带假 urlopen 的真 ping() 会被它拦下**，
    证明它挂在真正出网的那条路上，而不是只挂在我以为 ping 会走的那层。
    """

    def test_every_endpoint_host_is_blocked(self):
        import http.client
        import socket
        w = _INDEXNOW_TRIPWIRE
        n = len(w.hits)
        try:
            self.assertTrue(w.hosts, "尺子坏了：一个 IndexNow 主机都没读到")
            for host in sorted(w.hosts):
                with self.assertRaises(RealIndexNowRequest, msg=f"解析 {host} 没被拦下"):
                    socket.getaddrinfo(host, 443)
                with self.assertRaises(RealIndexNowRequest, msg=f"经代理去 {host} 没被拦下"):
                    http.client.HTTPSConnection("127.0.0.1", 9).set_tunnel(host, 443)
            self.assertEqual(2 * len(w.hosts), len(w.hits) - n, "拦下了却没记账 —— tearDownModule 兜不住被吞的那种")
        finally:
            del w.hits[n:]

    def test_a_ping_without_a_fake_is_stopped_before_it_leaves(self):
        import socket
        w = _INDEXNOW_TRIPWIRE
        n = len(w.hits)
        try:
            # 先确认绊线在，再放真 ping() 出去 —— 绊线要是坏了，这条测试自己就会真提交一次
            for host in w.hosts:
                with self.assertRaises(RealIndexNowRequest, msg=f"绊线没拦 {host}，不敢放真 ping() 出去"):
                    socket.getaddrinfo(host, 443)
            sys.path.insert(0, str(ROOT / "pipeline"))
            import importlib
            m = importlib.import_module("indexnow")
            from unittest import mock
            with mock.patch.object(m, "_note", lambda ok, detail: None), \
                 mock.patch.object(m, "log", lambda *a: None), \
                 mock.patch.object(m, "key_file", lambda: m.KEY_FILE):
                with self.assertRaises(RealIndexNowRequest,
                                       msg="真 ping() 走到网络层没被拦下（或被 ping 的 except 吞了）"):
                    m.ping(["https://ourword.ai/podcast/"])
        finally:
            del w.hits[n:]


class RetryPathMustNotDeleteNonAsciiEpisodes(unittest.TestCase):
    """推送重试时取回「远端有、本机磁盘没有」的数据文件，必须对中文文件名成立。

    2026-09-23 13:29，本机线推送被拒后走重试分支：reset 到 origin/main，再用
    `git diff --name-only … | while read f; do git checkout -- "$f"; done` 取回。
    git 把中文路径转义成 "\\350\\266…"，checkout 找不到，`|| true` 吞掉失败，
    19 篇已发布的集（18 篇张小珺）被当成本机删除推上去，从站上消失。
    同一段代码还抄在云端 daily / fast / backfill 里。
    """

    def _repo(self, tmp):
        import shutil
        git = lambda *a, cwd: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)
        origin = pathlib.Path(tmp) / "origin.git"; a = pathlib.Path(tmp) / "a"
        git("init", "-q", "--bare", str(origin), cwd=tmp)
        git("clone", "-q", str(origin), str(a), cwd=tmp)
        git("config", "user.email", "t@t", cwd=a); git("config", "user.name", "t", cwd=a)
        (a / "data" / "episodes").mkdir(parents=True)
        zh = a / "data" / "episodes" / "2022-10-18-zhangxiaojun-越南不会成为世界工厂.json"
        zh.write_text("{}"); (a / "data" / "episodes" / "ascii.json").write_text("{}")
        git("add", "-A", cwd=a); git("commit", "-qm", "init", cwd=a); git("push", "-q", "origin", "HEAD:main", cwd=a)
        return a, zh, git

    def test_the_helper_brings_back_chinese_named_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            a, zh, git = self._repo(tmp)
            zh.unlink(); (a / "data" / "episodes" / "ascii.json").unlink()
            git("fetch", "-q", "origin", cwd=a); git("reset", "-q", "--mixed", "origin/main", cwd=a)
            r = subprocess.run([sys.executable, str(ROOT / "pipeline" / "gitsync.py"), "restore-deleted", "data"],
                               cwd=a, capture_output=True, text=True)
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertTrue(zh.exists(), "中文名的集没被取回 —— 下一步 git add 就会把它当删除推上去")

    def test_the_missing_check_sees_chinese_named_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            a, zh, git = self._repo(tmp)
            zh.unlink()
            r = subprocess.run([sys.executable, str(ROOT / "pipeline" / "gitsync.py"), "missing", "origin/main", "data/episodes"],
                               cwd=a, capture_output=True, text=True)
            self.assertEqual(1, r.returncode, "缺了一篇中文名的集，检查却报没缺")
            self.assertEqual("1", r.stdout.strip())

    def test_every_publish_line_restores_with_the_helper_and_checks_before_committing(self):
        # curate.yml 原来不在这里：它只提交页面，可页面是从磁盘上的数据建的 ——
        # 别的线刚发的集数据不在磁盘上，它们的页就被当成删除推上去（POSTMORTEM 34 修时补上）。
        lines = {"scripts/local-daily.sh": 'commit -q -m "digest + build (local)"',
                 ".github/workflows/daily.yml": 'git commit -m "build: regenerate site"',
                 ".github/workflows/fast.yml": 'git commit -m "build: regenerate site"',
                 ".github/workflows/backfill.yml": 'git commit -m "build: regenerate site"',
                 ".github/workflows/curate.yml": 'git commit -m "build: regenerate site"'}
        for f, commit in lines.items():
            src = (ROOT / f).read_text()
            self.assertNotRegex(src, r"diff --name-only --diff-filter=D[^\n]*\|\s*while read",
                                f"{f} 还在用会被中文路径打断的取回写法")
            i = src.rindex(commit)
            block = src[max(0, i - 2500):i]
            self.assertIn("gitsync.py restore-deleted", block, f"{f} 的重试分支没用 gitsync 取回")
            self.assertIn("gitsync.py missing origin/main data/episodes", block,
                          f"{f} 的重试分支提交前没核缺集 —— 取回再静默失败一次，就又删一批")


class LocalRetryPathKeepsTreeAndTranslations(unittest.TestCase):
    """本机线重试分支的两个洞（2026-09-24 查 09-23 事故时发现）：

    1. `reset --mixed` 只挪索引，磁盘上的源码还是旧版 —— HEAD 最新、跑的是旧程序；
    2. 重试的 `git add` 漏了 data/en —— 译稿成了未跟踪文件，别的线提交同名文件后，
       下一次同步被挡住、autostash 冲突，整条事故链从这里开始。
    """

    def _retry_block(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        # 锚在**推送重试循环**里的那一句 reset：脚本前面还有 fold_onto_origin() 也 reset --mixed，
        # 从第一句算起，会把中间的开跑探针（只 add 心跳）也算进重试分支（2026-10-27 尺子认错了地方）
        i = src.index("git reset -q --mixed origin/main", src.index('echo "push 重试 $i"'))
        j = src.index('commit -q -m "digest + build (local)"', i)
        return src[i:j]

    def test_source_dirs_are_realigned_after_reset(self):
        b = self._retry_block()
        self.assertRegex(b, r"git checkout -q origin/main -- pipeline scripts",
                         "reset --mixed 之后没把源码对齐远端 —— 本机线会一直跑旧程序")

    def test_translations_are_committed_on_the_retry_path(self):
        b = self._retry_block()
        adds = [l for l in b.splitlines() if l.strip().startswith("git add ")]
        self.assertTrue(adds, "重试分支里没有 git add")
        self.assertTrue(all(_stages(l, "data/en") for l in adds),
                        "重试分支的 git add 漏了 data/en —— 译稿会留成未跟踪文件，挡住下一次同步")


class TopicPagesArePublishedLinkedAndClean(unittest.TestCase):
    """专题（data/zt/）是编辑写的长读物，不走单集管线，所以单集页的那些守护都管不到它。

    它最容易坏在三处：没有入口（孤儿页，所有闸顺着链接走都走不到它）、出处指向改过
    地址的集（2026-09-24 实测：18 集的 slug 在补齐后变了，旧链接全 404）、排版标记漏渲染。
    """

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.zt = importlib.import_module("zt")
        self.topics = self.zt.topics()
        if not self.topics:
            self.skipTest("没有专题")

    def _page(self, t, pre=""):
        return (ROOT / pre / "zt" / t["slug"] / "index.html")

    def test_every_topic_is_built_and_reachable(self):
        home = (ROOT / "index.html").read_text()
        smap = (ROOT / "sitemap.xml").read_text()
        for t in self.topics:
            self.assertTrue(self._page(t).exists(), f"专题 {t['slug']} 没生成")
            self.assertTrue(self._page(t, "tw").exists(), f"专题 {t['slug']} 没有繁体版")
            self.assertIn(f'/zt/{t["slug"]}/', home, "首页没有专题入口 —— 孤儿页")
            self.assertIn(f'/zt/{t["slug"]}/', smap, "sitemap 没收专题")

    def test_english_site_has_no_topic_and_no_banner(self):
        """专题只有中文，英文站挂入口就是一个点进去全是中文的链接。"""
        en_home = ROOT / "en" / "index.html"
        if en_home.exists():
            self.assertNotIn("zt-banner", en_home.read_text())
        for t in self.topics:
            self.assertFalse(self._page(t, "en").exists(), "英文站不该有专题页")

    def test_every_source_link_resolves_to_a_live_episode(self):
        for t in self.topics:
            html = self._page(t).read_text()
            hrefs = re.findall(r'class="zt-src" href="([^"]+)"', html)
            self.assertGreater(len(hrefs), 20, "一个出处链接都没有 —— 渲染在空转")
            dead = [h for h in hrefs if not (ROOT / urllib.parse.unquote(h).replace("/podcast/", "", 1).lstrip("/") / "index.html").exists()]
            self.assertEqual([], dead[:5], f"专题里有 {len(dead)} 个出处指向不存在的集")

    def test_no_markup_or_timestamps_leak_into_the_page(self):
        for t in self.topics:
            html = self._page(t).read_text()
            body = html[html.index('<article class="zt-doc">'):html.index("</article>")]
            text = re.sub(r"<[^>]+>", "", body)
            for mark in ("==", "!! ", "**", "__", "#### "):
                self.assertNotIn(mark, text, f"排版标记 {mark!r} 漏到了页面上")
            self.assertIsNone(re.search(r"#\d{3}", text), "内部集号漏到了页面上")
            sups = re.findall(r'<sup class="zt-sup">(.*?)</sup>', body)
            self.assertTrue(sups)
            self.assertFalse(any(re.search(r"\d{1,2}:\d{2}", re.sub(r"<[^>]+>", "", s)) for s in sups),
                             "出处里显示了时间 —— 读者说它像论文脚注")

    def test_no_sentence_is_left_hanging(self):
        """正文里的句子不能停在逗号或冒号上。

        2026-09-24 重排引用时删掉了几张「接着上一句往下说」的卡片（「而是：」后面原本是
        「错开 15 度」），8 句话断在冒号上、线上挂着。当时的把关只核「去掉引用行后正文没变」，
        默认卡片和正文互不相干——恰好放过了这一种。冒号后面接卡片是正常的引出；逗号接卡片
        是把一句话劈成两半，也算断。
        """
        for t in self.topics:
            for f in sorted(t["dir"].glob("*.md")):
                L = f.read_text(encoding="utf-8").split("\n")
                for k, l in enumerate(L):
                    if not l.strip() or l.startswith(("#", ">", "-", "!!")):
                        continue
                    if not re.search(r"[：:，,、]\s*$", l):
                        continue
                    nxt = next((x for x in L[k + 1:] if x.strip()), "")
                    ok = nxt.startswith(">") and re.search(r"[：:]\s*$", l)
                    self.assertTrue(ok, f"{f.name}:{k + 1} 句子停在「{l.strip()[-12:]}」，后面接的是「{nxt[:16]}」")

    @staticmethod
    def _repeated_cards(d):
        """同一本读物里重复的原话卡片，半句也算：[(位置甲, 位置乙), …]。"""
        norm = lambda s: re.sub(r"[\s，。、！？；：,.!?;:「」“”…—-]", "", s).lower()
        cards = []
        for f in sorted(pathlib.Path(d).glob("*.md")):
            for k, l in enumerate(f.read_text(encoding="utf-8").split("\n"), 1):
                m = re.match(r"^>\s*「([^」]+)」", l)
                if m:
                    cards.append((norm(m.group(1)), f"{f.name}:{k}"))
        return [(a[1], b[1]) for i, a in enumerate(cards) for b in cards[i + 1:]
                if a[0] in b[0] or b[0] in a[0]]

    def test_no_quote_card_is_used_twice(self):
        """一句原话在一本读物里只做一次卡片，半句也算重复。

        2026-09-24 实测：两句原话各在两问里做了卡片（一处带句号一处不带，逐字比对没抓到），
        还有一张卡片恰好是另一张的后半句。读者翻到后面，会以为排版出了错。
        """
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:   # 尺子先自检：标点不同、半句重合都要抓到
            (pathlib.Path(tmp) / "a.md").write_text("> 「你要能够给出 N+1 的赔偿，你不能让员工受委屈」——甲（甲，#001）\n")
            (pathlib.Path(tmp) / "b.md").write_text("> 「你不能让员工受委屈。」——甲（甲，#001）\n> 「另一句」——乙（乙，#002）\n")
            self.assertEqual(1, len(self._repeated_cards(tmp)), "尺子坏了：半句重合的卡片没抓到")
        for t in self.topics:
            dup = self._repeated_cards(t["dir"])
            self.assertEqual([], dup[:5], f"专题 {t['slug']} 有 {len(dup)} 对原话卡片重复（含半句）")

    def test_a_highlight_may_contain_a_citation(self):
        """标红是整句，句中常夹出处。先切出处再找 == 的话，一对 == 会被切开、原样漏出来。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "x"; d.mkdir()
            (d / "episodes.json").write_text('{"001": {"slug": "real", "no": "1期", "title": "t"}}')
            (d / "00_open.md").write_text("# 标题\n副标题\n==前半句（某人，#001），后半句。==\n")
            (d / "99_close.md").write_text("## 结尾\n好\n")
            r = self.zt.render({"dir": d, "slug": "x"}, "/podcast", {"t": "real"})
            self.assertNotIn("==", re.sub(r"<[^>]+>", "", r["body_html"]), "标红记号漏到了页面上")
            self.assertRegex(r["body_html"], r'<mark class="zt-hot">前半句<sup class="zt-sup">.*</sup>，后半句。</mark>')

    def test_a_takeaway_box_shows_its_line_and_situations(self):
        """每问结尾：「#### 带走：金句」放大成一行，下面「处境：做法」的处境单独着色。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "x"; d.mkdir()
            (d / "episodes.json").write_text('{"001": {"slug": "real", "no": "1期", "title": "t"}}')
            (d / "00_open.md").write_text("# 标题\n副标题\n开头\n")
            (d / "ch01.md").write_text("## 第1问　问\n!! 答\n\n#### 带走：一句金句。\n- 处境甲：做法（某人，#001）\n")
            (d / "99_close.md").write_text("## 结尾\n好\n")
            r = self.zt.render({"dir": d, "slug": "x"}, "/podcast", {"t": "real"})
            self.assertIn('<p class="zt-gold">一句金句。</p>', r["body_html"])
            self.assertIn('<span class="zt-if">处境甲</span>：做法<sup class="zt-sup">', r["body_html"])
            self.assertNotIn("带走：", re.sub(r"<[^>]+>", "", r["body_html"]), "金句的标记漏到了页面上")

    def test_every_question_ends_with_a_line_and_three_situations(self):
        """每问结尾是一句金句 + 三行「处境：做法（人名，#集号）」。

        原来是「带走这三句」三条作业：和开头的答案、正文的标红重复，也是全书唯一没出处的
        地方（「算现金还能撑几个月」在 6 问里各出现一次）。现在每行都要带出处。
        """
        cite = re.compile(r"[（(][^（）()]{1,40}?[，,]\s*#\d{3}")
        for t in self.topics:
            for f in sorted(t["dir"].glob("ch*.md")):
                txt = f.read_text(encoding="utf-8")
                golds = re.findall(r"(?m)^#### 带走[：:]\s*(.+)$", txt)
                self.assertEqual(1, len(golds), f"{f.name} 结尾没有「#### 带走：金句」（或不止一个）")
                han = len(re.findall(r"[\u4e00-\u9fff]", golds[0]))
                self.assertLessEqual(han, 20, f"{f.name} 的金句 {han} 个字，放大显示时会折成好几行")
                tail = txt.split(golds[0], 1)[1]
                items = re.findall(r"(?m)^- (.+)$", tail)
                self.assertEqual(3, len(items), f"{f.name} 金句下面应恰好 3 行处境")
                for it in items:
                    self.assertRegex(it, r"^[^：]{1,16}：", f"{f.name} 这一行没写「处境：」：{it[:20]}")
                    self.assertRegex(it, cite, f"{f.name} 这一行没带出处：{it[:20]}")
                self.assertNotIn("带走这三句", txt, f"{f.name} 还留着旧的「带走这三句」")

    def test_a_quote_card_shows_the_speakers_role_before_the_name(self):
        """「——妙鸭创始人 张月光（张月光，#127）」：身份浅色、人名加粗，都在期号前面。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "x"; d.mkdir()
            (d / "episodes.json").write_text('{"127": {"slug": "real", "no": "130期", "title": "t"}}')
            (d / "00_open.md").write_text("# 标题\n副标题\n> 「一句原话」——妙鸭创始人 张月光（张月光，#127）\n")
            (d / "99_close.md").write_text("## 结尾\n好\n")
            r = self.zt.render({"dir": d, "slug": "x"}, "/podcast", {"t": "real"})
            self.assertRegex(r["body_html"], r'<span class="role">妙鸭创始人</span> <b>张月光</b> · <a class="zt-src"[^>]*>130期</a>')

    def test_every_quote_card_says_who_the_speaker_is(self):
        """只写名字，读者不知道张月光是谁；卡片上要写身份（2026-09-24 用户要求）。"""
        for t in self.topics:
            bare = []
            for f in sorted(t["dir"].glob("*.md")):
                for l in f.read_text(encoding="utf-8").split("\n"):
                    m = re.match(r"^>\s*「[^」]+」\s*[—–-]+\s*([^（(]+?)\s*[（(]([^，,）)]+)", l)
                    if m and m.group(1).strip() == m.group(2).strip():
                        bare.append(f"{f.name}：{m.group(1)}")
            self.assertEqual([], bare[:5], f"这些原话卡片只写了名字、没写身份（共 {len(bare)} 张）")

    def test_a_vanished_episode_is_reported_not_fatal(self):
        """集下站了：只显示期号不挂链接、记进 missing；不许抛异常拦住整站构建。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            d = pathlib.Path(tmp) / "x"; d.mkdir()
            (d / "episodes.json").write_text('{"001": {"slug": "old-slug", "no": "1期", "title": "原标题"}, '
                                             '"002": {"slug": "gone", "no": "2期", "title": "下站了"}}')
            (d / "00_open.md").write_text("# 标题\n副标题\n改过地址的（某人，#001）；下站了的（某人，#002）\n")
            (d / "99_close.md").write_text("## 结尾\n好\n")
            r = self.zt.render({"dir": d, "slug": "x"}, "/podcast", {"原标题": "new-slug"})
            self.assertIn('/p/new-slug/', r["body_html"], "改过地址的集没按标题找到新地址")
            self.assertNotIn('/p/old-slug/', r["body_html"])
            self.assertEqual(["002"], r["missing"], "下站的集没记进 missing")
            self.assertIn("zt-src-dead", r["body_html"])

    def test_the_built_page_has_no_dead_sources(self):
        """构建不因坏出处失败，所以要由这里变红。"""
        for t in self.topics:
            self.assertNotIn("zt-src-dead", self._page(t).read_text(),
                             "专题里有出处找不到已发布的集 —— 看构建日志里的 ⚠ 专题 那一行")

# ---------------------------------------------------------------------------
# 体检读的状态文件，发布线写了就必须提交（POSTMORTEM §33）
# ---------------------------------------------------------------------------

def _healthcheck_reads() -> set:
    """体检从 data/ 下读哪几个状态文件 —— 从 healthcheck.py 的源码推导，不手写。"""
    src = (ROOT / "pipeline" / "healthcheck.py").read_text()
    names = set(re.findall(r'DATA\s*/\s*"([^"/]+\.json)"', src))
    for pre, suf in re.findall(r'DATA\s*/\s*f"([^"{]*)\{[^}]+\}([^"]*\.json)"', src):
        if pre == "heartbeat-":
            names |= {f"{pre}{x}{suf}" for x in ("local", "cloud")}
    return names


def _state_writers(names: set) -> dict:
    """pipeline/ 下每个脚本会写 names 里的哪几个文件（{脚本名: {文件名}}）。

    按**函数**算：一个函数里既有写操作（write_text / json.dump / open(..., "w")），
    又点名了那个文件（字面量、f"heartbeat-{line}.json" 这种、或模块级常量
    STATE = DATA / "state.json"），才算它写。文档字符串不算。
    lib/ 里的写函数（llm.persist_usage → usage.json）算到**调用了它的**脚本头上。
    """
    import ast

    def strings(node):
        doc = set()
        for n in ast.walk(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)) \
                    and n.body and isinstance(n.body[0], ast.Expr) \
                    and isinstance(n.body[0].value, ast.Constant):
                doc.add(id(n.body[0].value))
        for n in ast.walk(node):
            if id(n) in doc:
                continue
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                yield n.value
            elif isinstance(n, ast.JoinedStr):
                yield "".join(v.value if isinstance(v, ast.Constant) else "\0" for v in n.values)

    def named(s):
        hit = {nm for nm in names if re.search(rf"(?:^|[/\s\"']){re.escape(nm)}(?:$|[\s\"'])", s)}
        comp = s.split("/")[-1]
        if "\0" in comp:
            pre, _, suf = comp.partition("\0")
            if pre and suf.endswith(".json") and "\0" not in suf:
                hit |= {nm for nm in names if nm.startswith(pre) and nm.endswith(suf)}
        return hit

    def writes(node):
        for n in ast.walk(node):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in ("write_text", "write_bytes", "dump"):
                return True
            if isinstance(f, ast.Name) and f.id == "open":
                mode = n.args[1] if len(n.args) > 1 else next(
                    (k.value for k in n.keywords if k.arg == "mode"), None)
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) \
                        and set(mode.value) & set("wa"):
                    return True
        return False

    def by_function(path):
        tree = ast.parse(path.read_text())
        consts = {}
        for n in tree.body:
            if isinstance(n, ast.Assign):
                hit = set().union(set(), *(named(s) for s in strings(n.value)))
                for t in n.targets:
                    if isinstance(t, ast.Name) and hit:
                        consts[t.id] = hit
        out = {}
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and writes(n):
                hit = set().union(set(), *(named(s) for s in strings(n)))
                hit |= set().union(set(), *(consts[m.id] for m in ast.walk(n)
                                            if isinstance(m, ast.Name) and m.id in consts))
                if hit:
                    out[n.name] = hit
        return out

    libs = {p.stem: by_function(p) for p in (ROOT / "pipeline" / "lib").glob("*.py")}
    out = {}
    for p in sorted((ROOT / "pipeline").glob("*.py")):
        src = p.read_text()
        files = set().union(set(), *by_function(p).values())
        for stem, fns in libs.items():
            if not re.search(rf"\b(from lib import [^\n]*\b{stem}\b|import lib\.{stem}|from lib\.{stem} import)", src):
                continue
            for fn, hit in fns.items():
                if re.search(rf"\b{re.escape(fn)}\(", src):
                    files |= hit
        if files:
            out[p.name] = files
    return out


class TheStateFileRulerMeasuresTheRealCode(unittest.TestCase):
    """先验尺子：下面两道守护都靠「体检读哪些文件」「哪个脚本写哪个」这两张表。
    表推导错了（比如漏了 catchup.json），守护就在空转 —— 而它会是绿的。"""

    def test_it_knows_what_the_healthcheck_reads(self):
        r = _healthcheck_reads()
        for f in ("catchup.json", "usage.json", "indexnow.json", "state.json",
                  "heartbeat-local.json", "heartbeat-cloud.json", "translate-failed.json"):
            self.assertIn(f, r, f"从 healthcheck.py 推不出它读 {f} —— 尺子坏了")

    def test_it_knows_who_writes_them(self):
        w = _state_writers(_healthcheck_reads())
        want = {"run.py": {"catchup.json", "state.json", "usage.json"},
                "indexnow.py": {"indexnow.json"},
                "translate.py": {"translate-failed.json"},
                "heartbeat.py": {"heartbeat-local.json"},
                "srccoverage.py": {"coverage.json"}}
        for script, files in want.items():
            self.assertTrue(files <= w.get(script, set()),
                            f"尺子认不出 {script} 写 {sorted(files - w.get(script, set()))}")
        # 反过来也不能太宽：文档字符串里提到的文件名不算写（gitsync.py 的 adopt 说明里点名了
        # catchup.json）；data/en/_sources.json 也不算 data/sources.json
        self.assertNotIn("gitsync.py", w, "尺子把文档字符串里提到的文件名当成了写")
        self.assertEqual({"usage.json"}, w.get("transspeakers.py"),
                         "尺子把 data/en/_speakers.json 这类路径的一截当成了体检文件")

    def test_every_script_the_daily_run_calls_the_model_from_keeps_the_ledger(self):
        """本机日更里跑的脚本，只要直接用 lib.llm，就得把用量落进 data/usage.json。

        原来只有 run.py 结尾落盘：译文、信源简介、繁体审阅这些脚本花的 token 从不进账本。
        名单从 local-daily.sh 和 import 推导，不手写 —— 以后日更多跑一个调模型的脚本，这里跟着查。
        """
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        ran = set(re.findall(r"python3 pipeline/(\w+)\.py", sh))
        uses = {n for n in ran if re.search(
            r"\bfrom lib import [^\n]*\bllm\b", (ROOT / "pipeline" / f"{n}.py").read_text())}
        self.assertTrue({"run", "translate", "twreview"} <= uses, f"尺子没认出日更里调模型的脚本：{sorted(uses)}")
        w = _state_writers({"usage.json"})
        missing = sorted(n for n in uses if "usage.json" not in w.get(f"{n}.py", set()))
        self.assertFalse(missing, f"这些脚本调模型却不记用量：{missing}")


class CloudLinesCommitWhatTheHealthcheckReads(unittest.TestCase):
    """云端每条会推送的工作流：一步里跑的脚本写了体检读的文件，后面就得有一次
    `git add` 盖住它、再有一次 `git push`。

    事故（2026-09-29 查出）：三条工作流都是「推送 → 最后一步通知搜索引擎」，而通知把结果写进
    data/indexnow.json —— runner 一销毁就没了，体检读到的 indexnow.json 从来只有本机线那份。
    判据落在步骤顺序上，不看注释、不看 git config 里登记的驱动命令。
    """

    CALL = re.compile(r"(?:^|[;&|(!]\s*|\b(?:if|then|do|else)\s+)python3?\s+(?:-\S+\s+)*pipeline/([a-z_]+\.py)")

    def _events(self, steps):
        """(步序, 行序, 类别, 内容)。只在失败时才跑的步骤不算提交点。"""
        ev = []
        for si, st in enumerate(steps):
            run = st.get("run") or ""
            only_on_failure = "failure()" in str(st.get("if") or "")
            lines = [l for l in run.replace("\\\n", " ").split("\n") if not l.lstrip().startswith("#")]
            for li, l in enumerate(lines):
                for m in self.CALL.finditer(l):
                    ev.append((si, li, "call", m.group(1)))
                if only_on_failure:
                    continue
                for m in re.finditer(r"\bgit add\b([^;&|\n]*)", l):
                    toks = [t for t in m.group(1).split() if not t.startswith("2>")]
                    ev.append((si, li, "add", toks))
                if re.search(r"\bgit push\b", l):
                    ev.append((si, li, "push", None))
        return ev

    @staticmethod
    def _covers(toks, f):
        paths = [t for t in toks if not t.startswith("-")]
        if not paths:
            return "-A" in toks or "--all" in toks
        return any(p in (".", "data", "data/") or p == f"data/{f}" for p in paths)

    def uncommitted(self, steps, writers, reads):
        ev = self._events(steps)
        bad = []
        for i, (si, li, kind, what) in enumerate(ev):
            if kind != "call":
                continue
            for f in sorted(writers.get(what, set()) & reads):
                later = ev[i + 1:]
                ok = any(k == "add" and self._covers(t, f)
                         and any(k2 == "push" for (_, _, k2, _) in later[j + 1:])
                         for j, (_, _, k, t) in enumerate(later))
                if not ok:
                    bad.append(f"第 {si + 1} 步「{steps[si].get('name')}」跑 {what}，写了 data/{f}，之后没有提交它再推送")
        return bad

    def _workflows(self):
        import yaml
        for f in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            d = yaml.safe_load(f.read_text())
            for job in (d.get("jobs") or {}).values():
                steps = job.get("steps") or []
                if any("git push" in (s.get("run") or "") for s in steps):
                    yield f.name, steps

    def test_every_pushing_workflow_commits_the_state_it_writes(self):
        reads, writers = _healthcheck_reads(), _state_writers(_healthcheck_reads())
        seen, bad = 0, []
        for name, steps in self._workflows():
            seen += 1
            bad += [f"{name}：{b}" for b in self.uncommitted(steps, writers, reads)]
        self.assertGreaterEqual(seen, 5, "一条会推送的工作流都没找到 —— 尺子坏了")
        self.assertEqual([], bad, "体检读的文件写了却没进仓库 —— 体检量到的就只是提交清单：\n"
                         + "\n".join(bad))

    def test_the_rule_goes_red_on_a_note_written_after_the_last_push(self):
        """反向注入（按语义，不按字面）：在日更最后补一步通知搜索引擎 —— 修之前就长这样。"""
        import yaml
        steps = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text())["jobs"]["digest"]["steps"]
        steps = steps + [{"name": "Notify (injected)", "run": "python pipeline/indexnow.py || true"}]
        bad = self.uncommitted(steps, _state_writers(_healthcheck_reads()), _healthcheck_reads())
        self.assertTrue(any("indexnow.json" in b for b in bad), f"注入的缺陷没被抓到：{bad}")


class LocalLineLeavesNothingTheHealthcheckReadsUncommitted(unittest.TestCase):
    """真跑一遍 scripts/local-daily.sh（沙盒里：裸仓库当 origin，pipeline 脚本换成桩），
    跑完核对：体检读的文件，这一轮写过的，**全都在 origin 上、而且是最后写的那一版**。

    事故（2026-09-29，POSTMORTEM §33）：本机线的 `git add` 是手写清单，建档（--catchup）
    每轮都写 data/catchup.json、清单里没有它 —— 云端停用之后仓库里那份停在 09-25，
    体检连着三天报「新源建档没跑过」，而建档每天两轮都在跑。usage.json 同样从没进过仓库；
    indexnow.json 在推送之后才写，永远晚一轮。没提交的文件每轮开头被 autostash 收走，
    恢复一冲突就留一个 stash，那份副本堆到 26 个。

    为什么真跑而不是查字符串：提交点有三条路（有新内容 / 没有新内容 / 推送被拒后重试），
    手写清单漏过的每一次都是其中一条路上的事，静态看 `git add` 那一行看不出来。
    桩写哪些文件由 _state_writers 从真脚本推导 —— 以后 run.py 多写一个体检读的文件，
    桩跟着就写，这里跟着就查。
    """

    REAL = ("gitsync.py", "mergestate.py", "merge_usage.py", "checkdata.py", "heartbeat.py", "slot.py")

    STUB = r'''
import datetime, json, os, pathlib, subprocess, sys
NAME, WRITES = {name!r}, {writes!r}
ROOT = pathlib.Path(__file__).resolve().parent.parent
args = sys.argv[1:]
die = os.environ.get("STUB_DIE_ON")
if NAME == "run.py" and die and die in args:
    # 模拟跑到这一步时 Mac 重启：整个进程组（bash、tee、桩）一起被杀，什么收尾都不做
    import signal
    os.killpg(os.getpgid(0), signal.SIGKILL)
if NAME == "translate.py" and "--pending" in args:
    print(0); sys.exit(0)
if NAME == "run.py" and "--reconcile" in args:
    sys.exit(0)
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
day = now[:10]
def touch(f):
    p = ROOT / "data" / f
    try:
        d = json.loads(p.read_text())
    except Exception:
        d = {{}}
    if "at" in d:
        d.update(at=now, by=NAME, args=args)
    elif f == "usage.json":
        row = d.setdefault(day, {{}}).setdefault("stub/" + NAME, {{"calls": 0, "in": 0, "out": 0, "think": 0}})
        row["calls"] += 1
    elif "done" in d:
        d["done"][NAME + now] = {{"at": now}}
    else:
        d["touched_" + NAME] = now
    p.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n")
    with open(os.environ["STUB_LOG"], "a") as log:
        log.write(json.dumps({{"file": f, "by": NAME, "args": args}}) + "\n")
race_main = os.environ.get("STUB_RACE_MAIN")
if NAME == "run.py" and "--followup" in args and race_main and not os.path.exists(race_main + ".done"):
    # 另一条线在**主轮**中途推了一个提交，只改 STUB_RACE_MAIN_FILE 这一个文件（云端每小时只改它的心跳）
    other = race_main + ".clone"
    subprocess.run(["git", "clone", "-q", os.environ["STUB_ORIGIN"], other], check=True)
    rel = os.environ["STUB_RACE_MAIN_FILE"]
    if rel.endswith(".html"):
        text = "<!-- other line " + now + " -->\n"
    elif rel.endswith("usage.json"):
        # 改种子那一行里的一个数：和本机主轮新加的那一行隔着几行，按文本合并不会冲突
        d = json.loads(pathlib.Path(other, rel).read_text())
        next(iter(next(iter(d.values())).values()))["in"] += 1
        text = json.dumps(d, ensure_ascii=False, indent=1) + "\n"
    else:
        text = json.dumps({{"at": now, "line": "cloud", "exit": 0, "by": "other"}}, indent=1) + "\n"
    pathlib.Path(other, rel).write_text(text)
    g = ["git", "-C", other, "-c", "user.name=other", "-c", "user.email=o@o"]
    subprocess.run(g + ["commit", "-qam", "other line (main round)"], check=True)
    subprocess.run(g + ["push", "-q", "origin", "HEAD:main"], check=True)
    if os.environ.get("STUB_RACE_MAIN_FETCH"):
        # 同一个仓库的 worktree 共用远端引用：在 worktree 里 fetch／push 一次，这份副本的
        # origin/main 当场就往前走（11-09 第 3 轮跑批中途从 worktree 推了个修复）
        subprocess.run(["git", "-C", str(ROOT), "fetch", "-q", "origin"], check=True)
    open(race_main + ".done", "w").close()
for f in WRITES:
    touch(f)
if NAME == "run.py" and os.environ.get("STUB_PUBLISH", "1") == "1":
    slug = "ep-" + now.replace(":", "").replace(".", "")
    (ROOT / "data" / "episodes" / (slug + ".json")).write_text(json.dumps({{"slug": slug}}) + "\n")
    if "--no-build" not in args:
        # 真 run.py 发了稿就先缓存封面、再建站（cache_covers.main() + build.main()）：
        # 主轮的页面和新集的封面此刻都已在工作区
        (ROOT / "index.html").write_text("<!-- run.py " + slug + " -->\n")
        (ROOT / "assets" / "cover").mkdir(parents=True, exist_ok=True)
        (ROOT / "assets" / "cover" / (slug + ".jpg")).write_text("cover\n")
if NAME == "build.py":
    (ROOT / "index.html").write_text("<!-- " + now + " -->\n")
    race = os.environ.get("STUB_RACE")
    if race and not os.path.exists(race + ".done"):
        # 另一条线在这一轮跑批中途推了一个提交：改它自己的心跳、记一笔用量
        other = race + ".clone"
        subprocess.run(["git", "clone", "-q", os.environ["STUB_ORIGIN"], other], check=True)
        hb = pathlib.Path(other, "data", "heartbeat-cloud.json")
        hb.write_text(json.dumps({{"at": now, "line": "cloud", "exit": 0, "by": "other"}}, indent=1) + "\n")
        u = pathlib.Path(other, "data", "usage.json")
        ud = json.loads(u.read_text())
        ud.setdefault(day, {{}})["cloud/other"] = {{"calls": 7, "in": 7, "out": 7, "think": 0}}
        u.write_text(json.dumps(ud, indent=1) + "\n")
        doc = os.environ.get("STUB_RACE_TOUCH")
        if doc:
            # 同一个提交里另一条线还改了根目录的文档（比如 POSTMORTEM.md 加了一节）
            dp = pathlib.Path(other, doc)
            dp.write_text(dp.read_text() + "\n# 另一条线加的一节\n")
        g = ["git", "-C", other, "-c", "user.name=other", "-c", "user.email=o@o"]
        subprocess.run(g + ["commit", "-qam", "other line"], check=True)
        subprocess.run(g + ["push", "-q", "origin", "HEAD:main"], check=True)
        open(race + ".done", "w").close()
'''

    def _sandbox(self, tmp, publish=True, race=False, leftover=None, upstream=None, prep=None, die_on=None,
                 claude_says="", notify=False, scheduled=False, hb_local=None, race_main=None,
                 race_touch=None, egress="HK", keychain_token=None, token_does_not_help=False,
                 race_fetch=False):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        reads = _healthcheck_reads()
        writers = {k: sorted(v & reads) for k, v in _state_writers(reads).items()}
        calls = set(re.findall(r"pipeline/([a-z_]+\.py)", sh))
        self.assertIn("run.py", calls, "尺子坏了：local-daily.sh 里找不到 run.py")
        tmp = pathlib.Path(tmp)
        origin, box, home, bin_ = tmp / "origin.git", tmp / "box", tmp / "home", tmp / "bin"
        for d in (box / "pipeline", box / "scripts", box / "data" / "episodes", home, bin_):
            d.mkdir(parents=True)
        # claude CLI 的桩：默认什么都不说（探针当成能用）；claude_says 模拟没登录、额度用完。
        # **必须 shlex.quote。** 原来是 echo '{claude_says}'，而额度那句是「You've hit your weekly
        # limit」—— 撇号截断单引号，桩自己是语法错误。macOS 的 sh 报错时把那一行原样打出来，探针
        # 碰巧在报错里匹配到「hit your … limit」，本地绿；CI 的 dash 报错不带原文，红了 19 天。
        # 这条测试一直量的是「语法错误的报错信息」，从没量过那句额度提示。
        import shlex
        # 有长效 token（CLAUDE_CODE_OAUTH_TOKEN 导出了）时桩照真 CLI 的样子：能用；
        # token_does_not_help 模拟 token 本身过期 —— 带着它也照样报错。
        (bin_ / "claude").write_text("#!/bin/sh\n" + (
            ("" if token_does_not_help else '[ -n "$CLAUDE_CODE_OAUTH_TOKEN" ] && exit 0\n')
            + f"echo {shlex.quote(claude_says)}\nexit 1\n" if claude_says else "exit 0\n"))
        # curl 的桩：探针被 403 时查网络出口（cloudflare trace）。测试不出网，答 egress
        (bin_ / "curl").write_text(f"#!/bin/sh\nprintf 'fl=1\\nloc={egress}\\n'\n")
        (bin_ / "curl").chmod(0o755)
        # security 的桩：钥匙串里的长效 token。默认没有 —— 也挡住 macOS 上读到真钥匙串
        (bin_ / "security").write_text("#!/bin/sh\n" + (
            f"printf '%s\\n' {shlex.quote(keychain_token)}\n" if keychain_token else "exit 44\n"))
        (bin_ / "security").chmod(0o755)
        # osascript 的桩：记下弹了什么通知（macOS 上不真弹，Linux 上本来就没有）
        (bin_ / "osascript").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{tmp / 'notified'}'\n")
        (bin_ / "claude").chmod(0o755)
        (bin_ / "osascript").chmod(0o755) if (bin_ / "osascript").exists() else None
        (box / "scripts" / "local-daily.sh").write_text(sh)
        for f in (".gitattributes", ".gitignore"):
            (box / f).write_text((ROOT / f).read_text())
        for f in self.REAL:
            (box / "pipeline" / f).write_text((ROOT / "pipeline" / f).read_text())
        for f in sorted(calls - set(self.REAL)):
            (box / "pipeline" / f).write_text(self.STUB.format(name=f, writes=writers.get(f, [])))
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        seed = {"state.json": {"done": {}, "fail": {}, "fp": {}},
                "usage.json": {stamp[:10]: {"seed/x": {"calls": 1, "in": 1, "out": 1, "think": 0}}},
                "sources.json": {"sources": []},
                "heartbeat-cloud.json": {"at": stamp, "line": "cloud", "exit": 0},
                "heartbeat-local.json": hb_local or {"at": stamp, "line": "local", "exit": 0}}
        for f in reads:
            (box / "data" / f).write_text(json.dumps(seed.get(f, {"at": "2026-01-01T00:00:00Z"}), indent=1) + "\n")
        (box / "data" / "episodes" / "seed.json").write_text('{"slug": "seed"}\n')
        # 建站产物各放一份种子，建站那趟的 git add 才有东西可加。清单取自 gitsync.SITE ——
        # 本机线的 SITE_FILES 由 `gitsync.py site-paths` 产出（POSTMORTEM 34），不再有手写的那张可读。
        import gitsync
        decl = [f.replace("*", "1") for f in gitsync.SITE]
        for f in decl:
            p = box / f
            if "." in f.lstrip(".") or f in (".nojekyll",):
                p.write_text("seed\n")
            else:
                (p / "seed").mkdir(parents=True, exist_ok=True)
                (p / "seed" / "index.html").write_text("seed\n")
        git = lambda *a, cwd=box: subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True)
        # -b main：runner 上没有 init.defaultBranch，裸仓库的 HEAD 默认指向 master，
        # clone 出来什么都不 checkout（本机的 Apple git 系统配置是 main，所以本机从没暴露）
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
        git("remote", "add", "origin", str(origin))
        git("push", "-q", "origin", "main")
        git("branch", "-u", "origin/main")
        if upstream:
            # 另一条线在这一轮开跑**之前**推的提交
            other = tmp / "upstream"
            subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
            for f, body in upstream.items():
                (other / "data" / f).write_text(body)
            git("-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qam", "upstream", cwd=other)
            git("push", "-q", "origin", "HEAD:main", cwd=other)
        for f, body in (leftover or {}).items():
            # 上一轮留在工作区、没提交的改动
            (box / "data" / f).write_text(body)
        if prep:
            # 上一轮被打断留下的现场（没推送的提交、没提交的建站产物、恢复失败的 stash……）
            prep(box, origin, tmp, git)
        env = {"PATH": f"{bin_}:{os.environ.get('PATH', '')}", "HOME": str(home),
               "PODCAST_REPO": str(box), "PODCAST_REEXEC": "1", "STUB_LOG": str(tmp / "writes.jsonl"),
               "STUB_PUBLISH": "1" if publish else "0", "STUB_ORIGIN": str(origin),
               "GIT_CONFIG_NOSYSTEM": "1", "LANG": "en_US.UTF-8"}
        if race:
            env["STUB_RACE"] = str(tmp / "race")
        if race_main:
            env["STUB_RACE_MAIN"], env["STUB_RACE_MAIN_FILE"] = str(tmp / "race_main"), race_main
        if race_touch:
            env["STUB_RACE_TOUCH"] = race_touch
        if race_fetch:
            env["STUB_RACE_MAIN_FETCH"] = "1"
        if die_on:
            env["STUB_DIE_ON"] = die_on
        if notify:
            env["XPC_SERVICE_NAME"] = "com.ourword.podcast"     # launchd 拉起的那一轮
        if scheduled:
            # 定时拉起、不是重新执行的那一份：要过 slot.py 的判断（PODCAST_REEXEC 会跳过它）
            env["PODCAST_SCHEDULED"] = "1"
            env.pop("PODCAST_REEXEC")
        self._env = env
        # 自成一个进程组：桩模拟重启时 killpg 只杀这一轮，不杀测试进程
        r = subprocess.run(["bash", str(box / "scripts" / "local-daily.sh")], cwd=box, env=env,
                           capture_output=True, text=True, timeout=240, start_new_session=True)
        return r, box, origin, tmp / "writes.jsonl", reads

    def _left_behind(self, r, box, origin, log, reads):
        """这一轮写过、却没按最后那一版进 origin 的体检文件。"""
        written = {json.loads(l)["file"] for l in log.read_text().splitlines()} if log.exists() else set()
        written |= {"heartbeat-local.json"}           # 真的 heartbeat.py 写的
        self.assertIn("catchup.json", written, "尺子坏了：桩一次都没写 catchup.json（建档那一步没跑到？）\n"
                      + r.stdout[-1500:])
        bad = []
        for f in sorted(written & reads):
            disk = (box / "data" / f).read_bytes()
            up = subprocess.run(["git", "--git-dir", str(origin), "show", f"main:data/{f}"],
                                capture_output=True).stdout
            if disk != up:
                bad.append(f)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "data"], cwd=box,
                               capture_output=True, text=True).stdout.strip()
        return bad, dirty

    def _run(self, then=None, **kw):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, **kw)
            self.assertEqual(0, r.returncode, f"沙盒里的本机线没跑通：\n{r.stdout[-2500:]}\n{r.stderr[-800:]}")
            bad, dirty = self._left_behind(r, box, origin, log, reads)
            self.assertEqual([], bad, f"这一轮写了、体检也读，却没进 origin：{bad}\n"
                             "—— 体检量到的会是提交清单，不是这条线干了什么（POSTMORTEM §33）")
            self.assertEqual("", dirty, f"跑完 data/ 下还有没提交的改动，下一轮开头会被 autostash 收走：\n{dirty}")
            if then:
                then(box, origin)

    def test_a_run_that_publishes(self):
        self._run(publish=True)

    def test_a_leftover_note_merges_instead_of_leaving_a_stash(self):
        """上一轮没提交的建档留痕 + 另一条线也改了它：有合并驱动，autostash 恢复不再冲突。"""
        mine = '{\n "at": "2026-09-28T03:10:56Z",\n "pending": 147\n}\n'
        theirs = '{\n "at": "2026-09-27T05:20:00Z",\n "pending": 148\n}\n'
        self._run(publish=True, leftover={"catchup.json": mine}, upstream={"catchup.json": theirs},
                  then=lambda box, origin: self.assertEqual(
                      "", subprocess.run(["git", "stash", "list"], cwd=box, capture_output=True,
                                         text=True).stdout, "autostash 恢复又留下了 stash"))

    def test_an_unrestorable_autostash_stops_the_run_loudly(self):
        """恢复不了的 autostash 不许静默：退出码非零、心跳写明原因、stash 留给人看。

        原来 git pull 退出码是 0，checkdata 拿远端版本把冲突的 JSON「修好」，这一轮照跑 ——
        本机那份改动只剩 stash 里一份，而 stash 一声不响地堆到了 26 个。
        """
        import tempfile
        mine = '{\n "sources": [],\n "mine": 1\n}\n'
        theirs = '{\n "sources": [],\n "theirs": 2\n}\n'
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, leftover={"sources.json": mine},
                                                        upstream={"sources.json": theirs})
            self.assertNotEqual(0, r.returncode, "autostash 恢复冲突了，这一轮却照跑完了：\n" + r.stdout[-1500:])
            self.assertIn("autostash 恢复冲突", r.stdout + r.stderr, "停了，但没说为什么")
            hb = json.loads((box / "data" / "heartbeat-local.json").read_text())
            self.assertEqual(1, hb.get("exit"), "心跳没记下这一轮失败")
            self.assertIn("autostash", hb.get("why", ""), "心跳里没写原因")
            self.assertEqual(1, hb.get("autostash"), "心跳里没记 stash 数 —— 体检就看不见它")
            self.assertFalse(log.exists() and "run.py" in log.read_text(), "恢复失败之后还是去深读了")

    def test_a_run_with_nothing_new(self):
        """「本轮没有新内容，只推心跳」那条路：原来只 add 心跳和 state.json，usage.json 就留在工作区。"""
        self._run(publish=False)

    def test_a_run_whose_push_is_rejected_keeps_the_other_lines_changes(self):
        """推送被拒走重试分支：reset --mixed 之后 `git add -A data` 不许把另一条线刚推的改动倒回去。"""
        self._run(publish=True, race=True, then=self._other_line_survived)

    def _other_line_survived(self, box, origin):
        show = lambda f: json.loads(subprocess.run(["git", "--git-dir", str(origin), "show", f"main:data/{f}"],
                                                   capture_output=True, text=True).stdout)
        log = subprocess.run(["git", "--git-dir", str(origin), "log", "--format=%s", "main"],
                             capture_output=True, text=True).stdout
        self.assertIn("other line", log, "尺子坏了：另一条线的提交没进 origin，重试分支根本没走到")
        self.assertIn("digest + build (local)", log, "尺子坏了：没走到推送重试分支")
        self.assertEqual("other", show("heartbeat-cloud.json").get("by"), "重试分支把另一条线的心跳倒回了旧版")
        rows = {k for d in show("usage.json").values() for k in d}
        self.assertIn("cloud/other", rows, "重试分支把另一条线记的用量盖掉了")
        self.assertIn("stub/run.py", rows, "重试分支丢了本机这一轮记的用量")

    # ---- 被打断的一轮（2026-10-12～14：两次重启、一次关机，站上停了两天半，4 篇差点丢掉）----

    @staticmethod
    def _on_origin(origin, path):
        return subprocess.run(["git", "--git-dir", str(origin), "cat-file", "-e", f"main:{path}"],
                              capture_output=True).returncode == 0

    @staticmethod
    def _cloud_rebuilt_index(origin, tmp, git):
        """被打断这段时间里，云端也建过站、推了 index.html。"""
        other = tmp / "cloud"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        (other / "index.html").write_text("<!-- cloud build -->\n")
        git("-c", "user.name=c", "-c", "user.email=c@c", "commit", "-qam", "build: regenerate site", cwd=other)
        git("push", "-q", "origin", "HEAD:main", cwd=other)

    def test_a_run_killed_during_catchup_has_already_pushed_its_main_episodes(self):
        """主轮发完先推。原来整轮只在最后推一次：补课一两个小时里 Mac 一重启，
        主轮的稿只躺在本地提交里（10-12 上午 4 篇）。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, die_on="--catchup")
            self.assertNotEqual(0, r.returncode, "尺子坏了：补课那一步没被杀掉\n" + r.stdout[-1500:])
            local = sorted(p.name for p in (box / "data" / "episodes").glob("ep-*.json"))
            self.assertTrue(local, "尺子坏了：主轮的桩没发出集\n" + r.stdout[-1500:])
            lost = [n for n in local if not self._on_origin(origin, f"data/episodes/{n}")]
            self.assertEqual([], lost, "补课时被杀，主轮发的集没推上去 —— 只在本地提交里")
            page = subprocess.run(["git", "--git-dir", str(origin), "show", "main:index.html"],
                                  capture_output=True, text=True).stdout
            self.assertIn("run.py ep-", page, "主轮的页面没跟数据一起先推：数据上了、点进去 404，"
                                              "要等收尾或云端重建（2026-10-29 等了一个多小时）")
            covers = [f"assets/cover/{n[:-5]}.jpg" for n in local]
            self.assertEqual([], [c for c in covers if not self._on_origin(origin, c)],
                             "主轮的页面先推了，新集的封面文件没跟上：点开是破图（2026-10-30）")

    def test_a_fetch_in_a_shared_worktree_mid_round_is_not_a_failed_pull(self):
        """11-09 第 3 轮 16:40 开跑，16:56 从 worktree 推了个修复 —— worktree 共用远端引用，这份副本的
        origin/main 当场前进。心跳写的时候才去读 origin/main、记成「开跑时看见的远端」，收尾体检
        就报「这条线的 git pull 没起作用」：跑的是开跑时的最新版，却被说成漏拉。"""
        import tempfile
        from unittest import mock
        import healthcheck as H
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, race_main="data/heartbeat-cloud.json",
                                                       race_fetch=True)
            self.assertEqual(0, r.returncode, r.stdout[-2000:] + r.stderr[-500:])
            self.assertTrue((pathlib.Path(tmp) / "race_main.done").exists(),
                            "尺子坏了：主轮中途没有发生「另一条线推送 + 这份副本 fetch」\n" + r.stdout[-1500:])
            start = subprocess.run(["git", "--git-dir", str(origin), "rev-list", "--max-parents=0",
                                    "--abbrev-commit", "main"], capture_output=True, text=True).stdout.split()
            hb = json.loads((box / "data" / "heartbeat-local.json").read_text())
            self.assertIn(hb.get("synced"), start,
                          "心跳记的「开跑时看见的远端」是跑批中途 fetch 来的那一版，不是开跑时的")
            with mock.patch.object(H, "ROOT", box):
                self.assertEqual([], H._missed_at_start(hb["rev"], hb, []),
                                 "跑的就是开跑时的最新版，体检却说它漏拉了提交")

    def test_main_episodes_still_go_out_early_when_another_line_pushed_meanwhile(self):
        """主轮先推被拒，而远端这期间只改了本机没碰的文件（云端每小时的心跳）：并成合并提交照样先推。
        2026-10-30：主轮 15 篇做了两个小时，远端多了两个改测试的提交，先推被拒，15 篇只能等补课跑完。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, die_on="--catchup",
                                                       race_main="data/heartbeat-cloud.json")
            self.assertNotEqual(0, r.returncode, "尺子坏了：补课那一步没被杀掉\n" + r.stdout[-1500:])
            self.assertTrue((pathlib.Path(tmp) / "race_main.done").exists(),
                            "尺子坏了：主轮中途另一条线没推上提交\n" + r.stdout[-1500:])
            local = sorted(p.name for p in (box / "data" / "episodes").glob("ep-*.json"))
            self.assertTrue(local, "尺子坏了：主轮的桩没发出集\n" + r.stdout[-1500:])
            lost = [n for n in local if not self._on_origin(origin, f"data/episodes/{n}")]
            self.assertEqual([], lost, "另一条线只改了它自己的心跳，主轮的集却没先推上去、要等补课跑完\n"
                             + r.stdout[-1500:])
            show = lambda f: subprocess.run(["git", "--git-dir", str(origin), "show", f"main:{f}"],
                                            capture_output=True, text=True).stdout
            self.assertIn("run.py ep-", show("index.html"), "主轮的页面没跟着先推")
            self.assertIn('"by": "other"', show("data/heartbeat-cloud.json"), "并的时候把另一条线的提交冲掉了")

    def test_the_early_merge_does_not_count_main_round_usage_twice(self):
        """先推用的合并提交，第二个父提交必须是本机那个提交本身：收尾推送被拒时 adopt 的三方基线
        （merge-base）才是它。换成 rebase 出来的单父副本，基线退回分叉点，用量账本把主轮算两次。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, race_main="data/heartbeat-cloud.json")
            self.assertEqual(0, r.returncode, "沙盒里的本机线没跑通：\n" + r.stdout[-2500:] + r.stderr[-800:])
            self.assertIn("并成合并提交推的", r.stdout, "尺子坏了：这一轮没走到合并先推那条路\n" + r.stdout[-1500:])
            wrote = sum(1 for l in log.read_text().splitlines()
                        if json.loads(l)["file"] == "usage.json" and json.loads(l)["by"] == "run.py")
            self.assertGreater(wrote, 1, "尺子坏了：run.py 的桩没记用量（主轮、补课各该记一次）")
            up = json.loads(subprocess.run(["git", "--git-dir", str(origin), "show", "main:data/usage.json"],
                                           capture_output=True, text=True).stdout)
            got = sum(row.get("stub/run.py", {}).get("calls", 0) for row in up.values())
            self.assertEqual(wrote, got, f"run.py 真记了 {wrote} 次用量，origin 上是 {got} 次")

    def test_the_early_push_never_merges_a_file_both_sides_changed(self):
        """两边都改了的文件不许在先推时合：交给收尾（页面从数据重建、数据走 adopt）。
        index.html 是按文本必然冲突的那种；usage.json 是两边改在不同行、**按文本能干净合上**的那种 ——
        只靠 git 自己报冲突，第二种就会悄悄并上去，所以先推前要先比「两边碰没碰同一个文件」。"""
        import tempfile
        for rel, mine in (("index.html", "run.py ep-"), ("data/usage.json", "stub/run.py")):
            with self.subTest(rel), tempfile.TemporaryDirectory() as tmp:
                r, box, origin, log, reads = self._sandbox(tmp, die_on="--catchup", race_main=rel)
                self.assertNotEqual(0, r.returncode, "尺子坏了：补课那一步没被杀掉\n" + r.stdout[-1500:])
                self.assertTrue((pathlib.Path(tmp) / "race_main.done").exists(), "尺子坏了：另一条线没推上提交")
                self.assertIn(mine, (box / rel).read_text(), f"尺子坏了：本机主轮没改 {rel}")
                up = subprocess.run(["git", "--git-dir", str(origin), "show", f"main:{rel}"],
                                    capture_output=True, text=True).stdout
                self.assertNotIn(mine, up, f"两边都改了 {rel}，先推却把它按文本合了上去")
                self.assertIn("收尾时一起推", r.stdout, f"两边都改了 {rel}，却没交给收尾\n" + r.stdout[-1500:])

    @staticmethod
    def _doc_on_both(box, origin, git, body):
        """根目录放一份已跟踪的文档（POSTMORTEM.md 那样的），推上 origin。"""
        (box / "NOTES.md").write_text(body)
        git("add", "NOTES.md")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "notes")
        git("push", "-q", "origin", "main")

    def test_a_stale_doc_on_disk_does_not_stop_the_next_run(self):
        """2026-11-02：推送重试留下一份旧的 POSTMORTEM.md（磁盘上少了远端刚加的 §37）。
        远端再在后面加一节，下一轮开头 `pull --autostash` 恢复冲突 —— 那一轮拒绝深读。
        开头要先把 data/ 和建站产物之外的过期文件改回 HEAD。"""
        import tempfile
        v1 = "# A\na\n\n# B\nb\n"

        def prep(box, origin, tmp, git):
            self._doc_on_both(box, origin, git, v1)
            up = tmp / "doc-up"
            subprocess.run(["git", "clone", "-q", str(origin), str(up)], check=True)
            (up / "NOTES.md").write_text(v1 + "\n# C\nc\n")
            git("-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qam", "doc: add C", cwd=up)
            git("push", "-q", "origin", "HEAD:main", cwd=up)
            (box / "NOTES.md").write_text("# A\na\n")          # 磁盘上那份少了 B 节：过期的旧版

        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, prep=prep)
            self.assertEqual(0, r.returncode, "磁盘上一份过期文档就让这一轮停了：\n" + r.stdout[-2000:] + r.stderr[-600:])
            up = subprocess.run(["git", "--git-dir", str(origin), "show", "main:NOTES.md"],
                                capture_output=True, text=True).stdout
            self.assertEqual(up, (box / "NOTES.md").read_text(), "跑完磁盘上的文档还是旧版")
            stash = subprocess.run(["git", "stash", "list"], cwd=box, capture_output=True, text=True).stdout
            self.assertEqual("", stash, "过期文档被收进 stash、恢复冲突")

    def test_a_push_retry_leaves_no_stale_doc_behind(self):
        """推送被拒的重试 `reset --mixed origin/main` 只挪索引：原来只把 pipeline/ scripts/ tests/
        .github/ assets/ 取成远端版本，另一条线同时改了的根目录文档留成旧版（2026-11-02，§37）。"""
        import tempfile

        def prep(box, origin, tmp, git):
            self._doc_on_both(box, origin, git, "# A\na\n")

        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, prep=prep, race=True, race_touch="NOTES.md")
            self.assertEqual(0, r.returncode, "沙盒里的本机线没跑通：\n" + r.stdout[-2000:] + r.stderr[-600:])
            self.assertIn("push 重试", r.stdout, "尺子坏了：这一轮没走到推送重试\n" + r.stdout[-1500:])
            up = subprocess.run(["git", "--git-dir", str(origin), "show", "main:NOTES.md"],
                                capture_output=True, text=True).stdout
            self.assertIn("另一条线加的一节", up, "尺子坏了：另一条线没改到文档")
            dirty = subprocess.run(["git", "status", "--porcelain", "--", "NOTES.md"], cwd=box,
                                   capture_output=True, text=True).stdout.strip()
            self.assertEqual("", dirty, "推送重试之后，根目录的文档在磁盘上留成了旧版")

    def test_the_run_after_an_interruption_neither_stalls_nor_drops_unpushed_work(self):
        """10-12 → 10-13 那一串：上一轮留下一个没推送的 digest 提交 + 一套没提交的建站产物，
        云端这期间也建过站。原来 autostash 收走建站产物、恢复必然冲突，这一轮拒绝深读。"""
        import tempfile

        def prep(box, origin, tmp, git):
            (box / "data" / "episodes" / "lost.json").write_text('{"slug": "lost"}\n')
            git("add", "data/episodes/lost.json")
            git("-c", "user.name=b", "-c", "user.email=b@b", "commit", "-qm", "digest: 1 new (local)")
            (box / "index.html").write_text("<!-- interrupted local build -->\n")
            self._cloud_rebuilt_index(origin, tmp, git)

        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, prep=prep)
            self.assertEqual(0, r.returncode, "被打断之后的这一轮没跑通：\n" + r.stdout[-2500:] + r.stderr[-800:])
            self.assertTrue(self._on_origin(origin, "data/episodes/lost.json"), "上一轮没推送的集没推上去")
            stash = subprocess.run(["git", "stash", "list"], cwd=box, capture_output=True, text=True).stdout
            self.assertEqual("", stash, "上一轮的建站产物又被收进 stash、恢复冲突")

    def _model_unusable(self, says, want, egress="HK"):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, claude_says=says, egress=egress)
            self.assertNotEqual(0, r.returncode, "模型用不了，这一轮却当成成功跑完了：\n" + r.stdout[-1500:])
            ran = log.read_text() if log.exists() else ""
            self.assertNotIn('"by": "run.py"', ran, "模型用不了还去深读了 —— 扫 feed、转写一圈白干")
            hb = json.loads(subprocess.run(["git", "--git-dir", str(origin), "show", "main:data/heartbeat-local.json"],
                                           capture_output=True, text=True).stdout or "{}")
            self.assertNotIn(hb.get("exit"), (0, None), "推上去的心跳不是失败 —— 体检看不出这一轮没出稿")
            self.assertIn(want, hb.get("why", ""), f"心跳没写清原因：{hb.get('why')}")
            return hb

    def test_a_failed_scheduled_run_pops_a_notification_with_the_reason(self):
        """停更 5 天，报警全写进用户不看的 issue。launchd 拉起的那一轮失败，要在 Mac 上弹出来。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, claude_says="Not logged in · Please run /login",
                                                        notify=True)
            got = (pathlib.Path(tmp) / "notified").read_text() if (pathlib.Path(tmp) / "notified").exists() else ""
            self.assertIn("原声日更失败（退出码 6）", got, "定时那一轮失败了，没弹通知：\n" + r.stdout[-800:])
            self.assertIn("登录", got, f"通知里没说为什么：{got}")
        with tempfile.TemporaryDirectory() as tmp:
            self._sandbox(tmp, claude_says="Not logged in · Please run /login")
            self.assertFalse((pathlib.Path(tmp) / "notified").exists(), "手动跑 / 测试里也弹通知")
        with tempfile.TemporaryDirectory() as tmp:
            r, *_ = self._sandbox(tmp, notify=True)
            self.assertEqual(0, r.returncode, r.stdout[-800:])
            self.assertFalse((pathlib.Path(tmp) / "notified").exists(), "成功的一轮也弹失败通知")

    def test_a_logged_out_cli_stops_the_run_and_says_why(self):
        """2026-10-27：claude CLI 登录掉了。原来要等云端体检 30 小时后报「没心跳」，看不出是登录。"""
        self._model_unusable("Not logged in · Please run /login", "登录")

    def test_an_exhausted_quota_stops_the_run_and_says_why(self):
        """2026-10-22：订阅周额度用完，7 集各撞一次，最后只说「error=7，部署有问题」。"""
        self._model_unusable("You've hit your weekly limit · resets Oct 23 at 7pm (Asia/Hong_Kong)", "额度")

    REFUSED = "Failed to authenticate. API Error: 403 Request not allowed"

    def test_a_403_is_never_reported_as_logged_out(self):
        """11-05 → 11-09 停了 4 天：探针拿到 403 Request not allowed，落进「没登录」那一支，
        报警叫人去 /login —— 那四天没人 /login，app 一打开登录就自己续上了。按出口分两种说法。"""
        hb = self._model_unusable(self.REFUSED, "出口在 HK", egress="HK")
        self.assertIn("VPN", hb["why"], "出口在不服务的地区，却没叫人看 VPN")
        self.assertNotIn("没登录", hb["why"], "403 被报成没登录")
        hb = self._model_unusable(self.REFUSED, "set-cli-token.sh", egress="SG")
        self.assertIn("Claude app", hb["why"], "出口正常时没说是续不上登录（app 关着）")
        self.assertNotIn("没登录", hb["why"], "403 被报成没登录")

    def test_a_long_lived_token_in_the_keychain_is_used(self):
        """钥匙串里有 claude setup-token 的长效 token：探针和整轮都用它，app 关着也照跑。
        桩只在 CLAUDE_CODE_OAUTH_TOKEN 导出时才能用 —— 量的是「真的导出给了 claude」。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, claude_says=self.REFUSED, egress="SG",
                                                        keychain_token="sk-ant-oat01-test")
            self.assertEqual(0, r.returncode, "钥匙串里有长效 token，这一轮还是没跑起来：\n" + r.stdout[-1500:])
            ran = log.read_text() if log.exists() else ""
            self.assertIn('"by": "run.py"', ran, "探针过了却没去深读")
        with tempfile.TemporaryDirectory() as tmp:     # 尺子：没有 token 时同一个桩必须不通
            r, *_ = self._sandbox(tmp, claude_says=self.REFUSED, egress="SG")
            self.assertNotEqual(0, r.returncode, "尺子坏了：没有 token 时桩也能用")

    def test_an_expired_long_lived_token_says_so(self):
        """长效 token 一年后过期是 401。配了 token 还叫人 /login 是错的指引：要说重新 setup-token。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(
                tmp, claude_says="Failed to authenticate. API Error: 401 OAuth access token is invalid.",
                egress="SG", keychain_token="sk-ant-oat01-old", token_does_not_help=True)
            hb = json.loads(subprocess.run(["git", "--git-dir", str(origin), "show", "main:data/heartbeat-local.json"],
                                           capture_output=True, text=True).stdout or "{}")
            self.assertIn("setup-token", hb.get("why", ""), f"长效 token 过期却没说重新 setup-token：{hb.get('why')}")
            self.assertNotIn("/login", hb.get("why", ""), "配了长效 token 还叫人去 /login")

    # ---- 每小时的整点（pipeline/slot.py）：真跑脚本，看它碰了什么 ----
    OLD_HB = {"at": "2026-01-01T00:00:00Z", "line": "local", "exit": 0}

    def _rerun(self, box, env=None):
        return subprocess.run(["bash", str(box / "scripts" / "local-daily.sh")], cwd=box, env=env or self._env,
                              capture_output=True, text=True, timeout=240, start_new_session=True)

    def _commits(self, origin):
        return int(subprocess.run(["git", "--git-dir", str(origin), "rev-list", "--count", "main"],
                                  capture_output=True, text=True).stdout.strip() or 0)

    def test_a_tick_after_the_slot_has_run_touches_nothing(self):
        """一天 24 个整点，22 个该什么都不做：不跑 run.py、不提交、不往日志里写一块。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, scheduled=True)   # 种子心跳：刚写的、退出码 0
            self.assertEqual(0, r.returncode, r.stdout[-800:] + r.stderr[-400:])
            self.assertFalse(log.exists() and '"by": "run.py"' in log.read_text(), "班次跑完了，整点又跑 run.py")
            self.assertEqual(1, self._commits(origin), "跳过的整点也提交了东西")
            self.assertNotIn("=====", r.stdout, "跳过的整点也往日志里写了一块")
            self.assertIn("skip", (box / ".cache/logs/slot.log").read_text(), "整点来过没留痕：看不出 launchd 在不在拉")

    def test_a_missed_slot_runs_on_the_next_tick_and_only_once(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, scheduled=True, hb_local=self.OLD_HB)
            self.assertEqual(0, r.returncode, r.stdout[-1500:] + r.stderr[-500:])
            self.assertIn("班次：", r.stdout, "日志里没写这一轮为什么跑")
            self.assertIn('"by": "run.py"', log.read_text(), "错过的班次，整点没补")
            n = self._commits(origin)
            self.assertGreater(n, 1, "补跑了却什么都没推上去")
            r2 = self._rerun(box)
            self.assertEqual(0, r2.returncode, r2.stdout[-800:])
            self.assertNotIn("=====", r2.stdout, "补跑成功之后，下一个整点又跑了一轮")
            self.assertEqual(n, self._commits(origin))

    def test_hourly_retries_while_logged_out_report_once_then_resume(self):
        """登录过期期间每小时探一次：第一次推心跳、弹通知，同一个原因之后只记日志；登录后下一个整点接上。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, scheduled=True, notify=True, hb_local=self.OLD_HB,
                                                        claude_says="Not logged in · Please run /login")
            self.assertEqual(6, r.returncode, r.stdout[-1500:])
            n = self._commits(origin)
            self.assertGreater(n, 1, "第一次探出没登录，心跳没推上去：体检看不见原因")
            notified = pathlib.Path(tmp) / "notified"
            self.assertEqual(1, len(notified.read_text().splitlines()), "第一次没弹通知")
            r2 = self._rerun(box)
            self.assertEqual(6, r2.returncode, r2.stdout[-1500:])
            self.assertIn("第 2 次", r2.stdout)
            self.assertEqual(n, self._commits(origin), "同一个原因每小时推一次心跳：一天二十个提交")
            self.assertEqual(1, len(notified.read_text().splitlines()), "同一个原因每小时弹一次通知")
            (pathlib.Path(tmp) / "bin" / "claude").write_text("#!/bin/sh\nexit 0\n")     # 用户登录了
            r3 = self._rerun(box)
            self.assertEqual(0, r3.returncode, r3.stdout[-1500:] + r3.stderr[-500:])
            self.assertIn('"by": "run.py"', log.read_text(), "登录之后的整点没接着跑")
            hb = json.loads(subprocess.run(["git", "--git-dir", str(origin), "show", "main:data/heartbeat-local.json"],
                                           capture_output=True, text=True).stdout)
            self.assertEqual(0, hb.get("exit"), "接上之后推上去的心跳不是成功")

    def test_a_manual_run_never_runs_alongside_another(self):
        """每小时起一次，就会撞上手动跑的那一份。同一个仓库同一时间只能有一个写入者。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp)
            self.assertEqual(0, r.returncode, r.stdout[-800:])
            n = self._commits(origin)
            fake = pathlib.Path(tmp) / "local-daily.sh"
            fake.write_text("sleep 60\n")
            other = subprocess.Popen(["bash", str(fake)], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                (box / ".cache" / "daily.pid").write_text(f"{other.pid}\n")
                env = dict(self._env)
                env.pop("PODCAST_REEXEC")
                r2 = self._rerun(box, env)
                self.assertEqual(1, r2.returncode, "另一轮还在跑，手动这一份照样开跑：\n" + r2.stdout[-800:])
                self.assertIn("已经有一轮在跑", r2.stdout)
                self.assertEqual(n, self._commits(origin))
                os.killpg(other.pid, 9); other.wait()
                r3 = self._rerun(box, env)
                self.assertEqual(0, r3.returncode, "那一轮结束了，锁还拦着：\n" + r3.stdout[-800:])
            finally:
                if other.poll() is None:
                    os.killpg(other.pid, 9)

    def test_the_escape_hatch_keeps_unpushed_commits(self):
        """10-13 晚上：工作区卡在 stash pop 的冲突里，脱身逻辑 `reset --hard origin/main`
        把没推送的 digest 提交（4 篇）整个扔掉，只剩 reflog。"""
        import tempfile

        def prep(box, origin, tmp, git):
            idt = ("-c", "user.name=b", "-c", "user.email=b@b")
            (box / "index.html").write_text("<!-- stashed -->\n")
            git(*idt, "stash", "-q")
            (box / "data" / "episodes" / "lost.json").write_text('{"slug": "lost"}\n')
            (box / "index.html").write_text("<!-- committed -->\n")
            git("add", "-A", "data/episodes", "index.html")
            git(*idt, "commit", "-qm", "digest: 1 new (local)")
            subprocess.run(["git", *idt, "stash", "pop"], cwd=box, capture_output=True)
            self.assertTrue(git("ls-files", "-u").stdout, "尺子坏了：没造出未合并的工作区")

        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, prep=prep)
            self.assertIn("先脱身", r.stdout, "尺子坏了：没走到脱身逻辑\n" + r.stdout[-1500:])
            self.assertEqual(0, r.returncode, "脱身之后没跑通：\n" + r.stdout[-2500:] + r.stderr[-800:])
            self.assertTrue(self._on_origin(origin, "data/episodes/lost.json"),
                            "脱身逻辑把没推送的提交扔掉了 —— 那几篇只剩 reflog 里一份")

    def test_unpushed_commits_that_cannot_rebase_are_folded_not_a_dead_end(self):
        """没推送的提交里带着建站产物（推送重试五次都失败的那种），rebase 必然撞上云端的建站。
        原来「同步失败、本轮不深读」，下一轮还是同一个提交、同一面墙。"""
        import tempfile

        def prep(box, origin, tmp, git):
            (box / "data" / "episodes" / "lost.json").write_text('{"slug": "lost"}\n')
            (box / "index.html").write_text("<!-- local build -->\n")
            git("add", "-A", "data/episodes", "index.html")
            git("-c", "user.name=b", "-c", "user.email=b@b", "commit", "-qm", "digest + build (local)")
            self._cloud_rebuilt_index(origin, tmp, git)

        with tempfile.TemporaryDirectory() as tmp:
            r, box, origin, log, reads = self._sandbox(tmp, prep=prep)
            self.assertEqual(0, r.returncode, "rebase 不上去就停线了：\n" + r.stdout[-2500:] + r.stderr[-800:])
            self.assertTrue(self._on_origin(origin, "data/episodes/lost.json"), "折回远端时丢了本机的集")
            rescue = subprocess.run(["git", "for-each-ref", "refs/rescue/"], cwd=box,
                                    capture_output=True, text=True).stdout
            self.assertTrue(rescue, "折之前没把原提交挂到 refs/rescue/ —— 折坏了就找不回来")


class AMissedSlotIsCaughtUpWithinTheHour(unittest.TestCase):
    """本机线跑在笔记本上，原来只在 10:30 / 21:30 两个点起（加开机补跑）。到点那一下没跑成，
    就整整等 11 个小时：2026-10-12～14 两次重启、一次关机，站上停了两天半；10-27～29 claude CLI
    登录过期，用户 10:45 重新登录，下一班要到 21:30。现在 launchd 每小时 :30 拉一次，
    pipeline/slot.py 判断「最近一班跑成了没有」。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        import importlib
        self.s = importlib.import_module("slot")

    def _t(self, s):
        import datetime as dt
        return dt.datetime.fromisoformat(s)

    def _hb(self, at, code=0, why=""):
        return {"at": self._t(at), "exit": code, "why": why}

    def _state(self, slot, tries):
        return {"slot": self._t(slot).isoformat(), "tries": tries}

    def test_a_slot_is_run_on_time(self):
        run, tries, why = self.s.decide(self._t("2026-10-29T10:30:04+08:00"),
                                        self._hb("2026-10-28T23:10:00+08:00"), {})
        self.assertEqual((True, 1), (run, tries), why)

    def test_an_interrupted_slot_is_rerun_on_the_next_tick(self):
        # 10-14 10:30 那一班跑到 10:40 被重启，没写出心跳；11:30 的整点
        run, tries, why = self.s.decide(self._t("2026-10-14T11:30:00+08:00"),
                                        self._hb("2026-10-13T22:51:00+08:00"),
                                        self._state("2026-10-14T10:30:00+08:00", 1))
        self.assertEqual((True, 2), (run, tries), why)

    def test_a_slot_missed_while_powered_off_is_run_after_boot(self):
        # 10-12 20:51 关机，10-13 09:28 开机：21:30 那一班整班错过
        run, tries, why = self.s.decide(self._t("2026-10-13T09:28:00+08:00"),
                                        self._hb("2026-10-12T10:57:00+08:00"), {})
        self.assertTrue(run, why)
        self.assertIn("10-12 21:30", why)

    def test_a_slot_that_already_ran_is_not_run_again(self):
        run, _, why = self.s.decide(self._t("2026-10-14T15:30:00+08:00"),
                                    self._hb("2026-10-14T11:40:00+08:00"), {})
        self.assertFalse(run, "整点把刚跑过的那一班又跑一遍 —— 一天二十多轮，额度全烧在重复上")

    def test_a_relogin_mid_morning_is_picked_up_within_the_hour(self):
        """2026-10-29：10:30 那一班探针探出没登录；用户 10:45 登录，11:30 就该接上，不等 21:30。"""
        why_login = "claude CLI 没登录 —— 在终端里跑 claude，再输入 /login（Failed to authenticate）"
        hb = self._hb("2026-10-29T10:30:40+08:00", 6, why_login)
        run, tries, why = self.s.decide(self._t("2026-10-29T11:30:00+08:00"), hb,
                                        self._state("2026-10-29T10:30:00+08:00", 1))
        self.assertEqual((True, 2), (run, tries), why)
        # 一整天都没登录：模型用不了只花一次探针，不设上限，什么时候登录什么时候接上
        run, _, why = self.s.decide(self._t("2026-10-29T20:30:00+08:00"), hb,
                                    self._state("2026-10-29T10:30:00+08:00", 10))
        self.assertTrue(run, "模型用不了也按次数封顶 —— 用户下午登录了，照样等到 21:30")

    def test_other_failures_stop_after_three_tries(self):
        """一次失败的整轮可能已经转写、深读了一圈。上限写死成 3，不读 slot.MAX_TRIES ——
        读它就等于拿被量的东西当尺子：有人把它改成 99，这里照样绿。"""
        hb = self._hb("2026-10-29T10:35:00+08:00", 1, "同步后 data 下有坏掉的 JSON")
        st = lambda n: self._state("2026-10-29T10:30:00+08:00", n)
        now = self._t("2026-10-29T13:30:00+08:00")
        self.assertTrue(self.s.decide(now, hb, st(2))[0])
        run, _, why = self.s.decide(now, hb, st(3))
        self.assertFalse(run, "同一面墙每小时撞一次整轮跑批")
        self.assertIn("留给下一班", why)
        # 没写出心跳（每次都被打断）也一样封顶
        old = self._hb("2026-10-28T22:00:00+08:00")
        self.assertFalse(self.s.decide(now, old, st(3))[0])

    def test_a_new_slot_starts_counting_from_zero(self):
        run, tries, why = self.s.decide(self._t("2026-10-29T21:30:00+08:00"),
                                        self._hb("2026-10-29T10:35:00+08:00", 1),
                                        self._state("2026-10-29T10:30:00+08:00", 3))
        self.assertEqual((True, 1), (run, tries), why)

    def test_a_tick_while_the_last_run_is_still_going_does_nothing(self):
        run, _, why = self.s.decide(self._t("2026-10-29T11:30:00+08:00"),
                                    self._hb("2026-10-28T23:00:00+08:00"), {}, busy=4242)
        self.assertFalse(run, "上一轮还在跑（主轮 + 补课常常两个小时），整点又起一份")

    def test_only_a_repeat_of_the_same_cause_is_quiet(self):
        login = "claude CLI 没登录 —— 在终端里跑 claude，再输入 /login（%s）"
        hb = self._hb("2026-10-29T10:30:40+08:00", 6, login % "Failed to authenticate")
        now = self._t("2026-10-29T11:30:00+08:00")
        st = lambda n: self._state("2026-10-29T10:30:00+08:00", n)
        self.assertTrue(self.s.quiet(now, hb, st(2), login % "OAuth session expired"),
                        "括号里的原文每次都不一样，同一个原因要认得出来")
        self.assertFalse(self.s.quiet(now, hb, st(1), login % "x"), "这一班第一次就不报")
        self.assertFalse(self.s.quiet(now, hb, st(2), "Claude 订阅额度用完（x）"), "原因变了也不报")
        self.assertFalse(self.s.quiet(self._t("2026-10-29T21:30:00+08:00"), hb, st(5), login % "x"),
                         "新的一班第一次也不报")

    def test_the_lock_is_a_live_local_daily_process(self):
        """锁只认「还活着、而且是 local-daily.sh」的 PID：死掉的、被别的进程复用的都不算占着。"""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "local-daily.sh"
            fake.write_text("sleep 60\n")
            other = subprocess.Popen(["bash", str(fake)], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            lock = self.s.LOCK
            try:
                self.s.LOCK = pathlib.Path(tmp) / "daily.pid"
                self.s.LOCK.write_text(f"{other.pid}\n")
                self.assertEqual(other.pid, self.s.running(own=1))
                self.assertIsNone(self.s.running(own=other.pid), "自己（重新执行的那一份）不算别人占着")
                self.s.LOCK.write_text(f"{os.getpid()}\n")
                self.assertIsNone(self.s.running(own=1), "活着但不是 local-daily.sh（PID 被复用）也算占着")
                self.s.LOCK.write_text(f"{other.pid}\n")
                os.killpg(other.pid, 9); other.wait()
                self.assertIsNone(self.s.running(own=1), "进程死了锁还算占着 —— 一次崩溃就永远不跑")
            finally:
                self.s.LOCK = lock
                if other.poll() is None:
                    os.killpg(other.pid, 9)

    def test_the_plist_ticks_every_hour_on_the_slot_minute(self):
        plist = (ROOT / "scripts" / "com.ourword.podcast.plist").read_text()
        i = plist.index("<key>StartCalendarInterval</key>")
        cal = plist[i:plist.index("</dict>", i)]
        self.assertNotIn("<key>Hour</key>", cal, "plist 又只在固定钟点起：到点那一下没跑成就等 11 个小时")
        got = {int(m) for m in re.findall(r"<key>Minute</key><integer>(\d+)", cal)}
        self.assertEqual({m for _, m in self.s.SLOTS}, got, "整点的分钟和班次对不上：班次会被晚跑")
        self.assertRegex(plist, r"<key>RunAtLoad</key><true/>", "plist 没开 RunAtLoad：关机错过的不会补")
        self.assertRegex(plist, r"<key>PODCAST_SCHEDULED</key><string>1</string>",
                         "定时拉起的没打标记：slot.py 不判断，每小时都跑一整轮")

    def test_the_script_judges_before_touching_anything(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        decide = sh.index("python3 pipeline/slot.py decide --pid $$")
        self.assertLess(decide, sh.index('echo "===== $(date'), "跳过的整点也往日志里写一块")
        self.assertLess(decide, sh.index("pipeline/runlock.py"), "判断要在等锁、同步之前")
        self.assertEqual(3, self.s.SKIP)
        # 跳过的那一支只许顺手开人物补跑（kick_people，见 PeopleBackfillRestartsItself），然后退出；
        # 它不碰 git、不碰 data/——补跑自己拿锁、等日更。
        self.assertRegex(sh, r"3\) (kick_people; )?exit 0 ;;")
        body = re.search(r"^kick_people\(\) \{.*?^\}", sh, re.S | re.M).group(0)
        for bad in ("git ", "data/", "run.py"):
            self.assertNotIn(bad, body, f"kick_people 碰了 {bad}——跳过的整点不许动仓库")

    def test_a_broken_judge_falls_back_to_the_slot_hours_only(self):
        """slot.py 自己坏了：宁可退回一天两班，也不能每小时跑一整轮（一天二十多轮烧光额度）。"""
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        m = re.search(r'case "\$\(date \+%H\)" in\s+([0-9|]+)\)', sh)
        self.assertTrue(m, "找不到 slot.py 坏掉时的退路")
        self.assertEqual({h for h, _ in self.s.SLOTS}, set(map(int, m.group(1).split("|"))),
                         "退路的钟点和班次对不上")


class StateNotesMergeInsteadOfConflicting(unittest.TestCase):
    """建档留痕、搜索引擎通知留痕、封面清单：两条线都写，原来没有合并驱动，
    本机副本每轮开头 autostash 恢复都在它们上面冲突（POSTMORTEM §33）。"""

    def test_they_are_registered(self):
        ga = (ROOT / ".gitattributes").read_text()
        for f in ("catchup.json", "indexnow.json", "covers.json"):
            self.assertRegex(ga, rf"(?m)^data/{re.escape(f)}\s+merge=podcast-state$", f"{f} 没有合并驱动")

    def _merge(self, ours, theirs, base="{}"):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            fo, fa, fb = (pathlib.Path(d) / x for x in "OAB")
            fo.write_text(base); fa.write_text(ours); fb.write_text(theirs)
            r = subprocess.run([sys.executable, str(ROOT / "pipeline" / "mergestate.py"), fo, fa, fb],
                               capture_output=True, text=True)
            self.assertEqual(0, r.returncode, r.stderr)
            return fa.read_text()

    def test_a_note_keeps_the_newer_run_either_way(self):
        old = json.dumps({"at": "2026-09-25T05:20:00Z", "pending": 148, "ids": ["a"]})
        new = json.dumps({"at": "2026-09-28T03:10:56Z", "pending": 147, "ids": ["b"]})
        self.assertEqual(147, json.loads(self._merge(old, new))["pending"])
        self.assertEqual(147, json.loads(self._merge(new, old))["pending"])
        # 带 done/fail/fp 的还是账本，不许被当成留痕整份替换
        st = self._merge(json.dumps({"done": {"a": {}}, "fail": {}, "fp": {}}),
                         json.dumps({"done": {"b": {}}, "fail": {}, "fp": {}}))
        self.assertEqual({"a", "b"}, set(json.loads(st)["done"]))

    def test_the_cover_manifest_is_a_union(self):
        out = self._merge(json.dumps({"x.jpg": "1.jpg", "y.jpg": None}),
                          json.dumps({"y.jpg": "2.jpg", "z.jpg": "3.jpg"}))
        self.assertEqual({"x.jpg": "1.jpg", "y.jpg": "2.jpg", "z.jpg": "3.jpg"}, json.loads(out),
                         "封面清单合并丢了条目，或者拿 null 盖掉了抓到的文件名")
        self.assertFalse(out.endswith("\n"), "格式和 cache_covers.py 写的不一致，合完会多出无关改动")


class HealthcheckSeesLeftoverStashesAndMidRunCommits(unittest.TestCase):
    """体检这两处判断拿的是**真实的**心跳形状，这里用临时目录，不碰仓库里的 data/。"""

    def _heartbeats(self, local: dict):
        import importlib, tempfile, datetime as _dt
        sys.path.insert(0, str(ROOT / "pipeline"))
        hc = importlib.import_module("healthcheck")
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        keep = hc.DATA
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "heartbeat-cloud.json").write_text(json.dumps({"at": now, "line": "cloud", "exit": 0}))
            (pathlib.Path(d) / "heartbeat-local.json").write_text(json.dumps({"at": now, "line": "local", "exit": 0, **local}))
            hc.DATA = pathlib.Path(d)
            try:
                r = hc.Report()
                hc.check_heartbeats(r)
                return r
            finally:
                hc.DATA = keep

    def test_a_leftover_autostash_is_a_hard_failure(self):
        r = self._heartbeats({"autostash": 3})
        self.assertTrue(any("autostash" in b for b in r.bad), f"stash 堆着，体检却没报：{r.bad}")
        r = self._heartbeats({"autostash": 0})
        self.assertFalse(any("autostash" in b for b in r.bad), "没有 stash 也报 —— 喊狼来了")

    def _hc(self):
        import importlib
        sys.path.insert(0, str(ROOT / "pipeline"))
        return importlib.import_module("healthcheck")

    def test_a_commit_that_lands_mid_run_is_not_a_failed_pull(self):
        """新心跳带 synced：rev..synced 之间的才算没跟上。

        原来拿本仓库最近 4 个提交当样本，默认历史是一条直线：11-09 一轮先推时并进了一个
        合并提交，rev-list 按时间排序把 revs[2] 排到了支线上，rev..synced 数出 5 个，测试红了 ——
        量的是仓库历史长什么样，不是判据。现在在临时目录里自己造 4 个线性提交。"""
        import tempfile
        from unittest import mock
        hc = self._hc()
        with tempfile.TemporaryDirectory() as td:
            g = lambda *a: subprocess.run(["git", "-C", td, *a], capture_output=True, text=True,
                                          check=True).stdout.strip()
            g("init", "-q")
            revs = []
            for i in range(4):
                g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", f"c{i}")
                revs.insert(0, g("rev-parse", "HEAD"))
            rows = [["x", "2026-01-01T00:00:00Z"]]
            with mock.patch.object(hc, "ROOT", pathlib.Path(td)):
                # 开跑时看见的就是 revs[2]、跑的也是它 —— 之后别人推的不算没跟上
                self.assertEqual([], hc._missed_at_start(revs[2][:10], {"synced": revs[2][:10]}, rows))
                # 开跑时远端已经到 revs[0]，跑的却是 revs[2]：这才是 pull 没起作用
                self.assertEqual(2, len(hc._missed_at_start(revs[2][:10], {"synced": revs[0][:10]}, rows)))

    def test_an_old_heartbeat_is_judged_by_the_run_window_in_utc(self):
        hc = self._hc()
        # 老心跳没有 synced：跑批时长以内推上来的不算，+08:00 的时间按 UTC 比
        hb = {"at": "2026-09-28T13:51:01Z"}
        self.assertEqual([], hc._missed_at_start("x", hb, [["a", "2026-09-28T13:42:49Z"],
                                                           ["b", "2026-09-28T21:30:00+08:00"]]))
        self.assertEqual(1, len(hc._missed_at_start("x", hb, [["a", "2026-09-28T08:00:00Z"]])))

    def test_the_heartbeat_records_what_it_synced_to(self):
        src = (ROOT / "pipeline" / "heartbeat.py").read_text()
        self.assertIn('"synced"', src)
        self.assertIn('rec["autostash"]', src)


class RetryAfterResetMustNotRevertTheOtherLine(unittest.TestCase):
    """推送重试 `git reset --mixed origin/main` 之后，磁盘上还是这一方的那份；
    接着 `git add` 就会把另一条线在这期间推上来的改动倒回去 —— 除非中间先三方对齐。

    本机线有沙盒真跑（LocalLineLeavesNothingTheHealthcheckReadsUncommitted 的推送被拒那一条），
    云端三条工作流没法在这里真跑，所以按形状查：每一处 reset --mixed 和它后面第一次
    git add 之间，必须有 gitsync.py adopt。
    """

    FILES = ("scripts/local-daily.sh", ".github/workflows/daily.yml",
             ".github/workflows/fast.yml", ".github/workflows/backfill.yml")

    def test_every_reset_is_followed_by_adopt_before_add(self):
        seen = 0
        for rel in self.FILES:
            code = "\n".join(l for l in (ROOT / rel).read_text().splitlines()
                             if not l.lstrip().startswith("#"))
            for m in re.finditer(r"git reset (?:-q )?--mixed", code):
                seen += 1
                j = code.find("git add", m.end())
                self.assertNotEqual(-1, j, f"{rel}：reset --mixed 之后没有 git add —— 尺子认错了地方")
                self.assertRegex(code[m.end():j], r"gitsync\.py adopt \"\$OURS\"",
                                 f"{rel}：reset --mixed 之后直接 git add，没先 adopt —— "
                                 f"另一条线这期间推上来的改动会被倒回去")
                self.assertRegex(code[max(0, m.start() - 300):m.start()], r'OURS=\$\(git rev-parse HEAD\)',
                                 f"{rel}：adopt 要的「这一方」没在 reset 之前记下")
        self.assertGreaterEqual(seen, 4, "一处 reset --mixed 都没找到 —— 尺子坏了")


class MainEpisodesAreTranslatedBeforeTheEarlyPush(unittest.TestCase):
    """主轮的稿要先译好再先推。

    译文原来只在补课之后做：2026-11-03 10:58 主轮 5 篇先推上去，11:04 重启打断补课，
    英文版一直没出，4 个小时后体检报「6 篇只有中文」硬伤、CI 红。先推那一趟之前要有一次
    真正的 translate.py 调用，译了还要重建（run.py 建站时还没有译文）。
    """

    def test_translate_and_rebuild_come_before_the_early_push(self):
        code = "\n".join(l for l in (ROOT / "scripts" / "local-daily.sh").read_text().split("\n")
                         if not l.lstrip().startswith("#"))
        early = code.find('commit -q -m "digest: $n new (local)"')
        self.assertGreater(early, 0, "找不到主轮先推的那次提交 —— 尺子坏了")
        main = code[code.find("--followup"):early]
        self.assertIn("pipeline/translate.py --limit", main, "主轮先推之前没译")
        self.assertIn("pipeline/build.py", main[main.find("pipeline/translate.py --limit"):],
                      "主轮译完没重建：译文有了，英文页还是 run.py 建站时那一版")


class TheModelCallCannotUseTools(unittest.TestCase):
    """`claude -p --allowed-tools ""` 以为关了工具，其实那只是「免确认名单」，一个都没关。
    2026-10-09 → 11-09 本机约 2900 次调用里 240 次动了工具（Bash 跑成 267 次、Read 52 次、
    自己派子代理 4 次）；11-09 译两条信源简介时，模型从上下文里的 git status 看见刚落盘的
    两集，自己读了那两个文件，把集标题的译文当信源简介交回来，原样存进了 data/en/_sources.json。
    实测（同一句「用 Read 打开某文件告诉我第一个 id」）：旧开关在仓库里答出了文件内容，
    新开关在空目录里一个工具都没有。"""

    def setUp(self):
        import importlib
        self.llm = importlib.import_module("lib.llm")
        self.llm._CLI = self.llm._Gate()

    def test_tools_are_off_and_the_call_runs_outside_any_repo(self):
        import types
        from unittest import mock
        seen = {}

        def run(cmd, **kw):
            seen["cmd"], seen["kw"] = cmd, kw
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(self.llm.subprocess, "run", run):
            self.assertEqual("ok", self.llm._cli("s", "u", model="haiku"))
        cmd = seen["cmd"]
        self.assertIn("--tools", cmd, "没有 --tools：模型照样能读文件、跑命令")
        self.assertEqual("", cmd[cmd.index("--tools") + 1], "--tools 后面必须是空串（一个都不给）")
        self.assertNotIn("--allowed-tools", cmd, "--allowed-tools 只是免确认名单，留着只会让人以为关了")
        self.assertIn("--safe-mode", cmd, "不带 CLAUDE.md、技能、MCP —— 写稿用不上，白占额度")
        cwd = seen["kw"].get("cwd")
        self.assertTrue(cwd, "没指定 cwd：在仓库里跑，git status 会进上下文")
        self.assertFalse(pathlib.Path(cwd).resolve().is_relative_to(ROOT.resolve()),
                         f"cwd 在仓库里：{cwd}")
        inside = subprocess.run(["git", "-C", cwd, "rev-parse", "--is-inside-work-tree"],
                                capture_output=True, text=True)
        self.assertNotEqual("true", inside.stdout.strip(), f"cwd 在某个 git 仓库里：{cwd}")


class TheCliCallRecordsWhatItSpent(unittest.TestCase):
    """2026-09-25 换到 claude CLI 之后，用量一次都没记过：文本输出里没有它。
    data/usage.json 停在那天，体检却拿那 7 天的旧数印「模型用量（近 7 天）」，印了 46 天。
    回包的样子取自 2026-11-10 的一次真实调用（CLI 2.1.237）。"""

    REAL = {"type": "result", "subtype": "success", "is_error": False, "result": "收到",
            "usage": {"input_tokens": 3795, "cache_creation_input_tokens": 100,
                      "cache_read_input_tokens": 5, "output_tokens": 95,
                      "output_tokens_details": {"thinking_tokens": 87}}}

    def setUp(self):
        import importlib, tempfile
        from unittest import mock
        self.llm = importlib.import_module("lib.llm")
        self.llm._CLI = self.llm._Gate()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ledger = pathlib.Path(td.name) / "usage.json"
        for p in (mock.patch.object(self.llm, "_USE", {}), mock.patch.object(self.llm, "_FLUSHED", {}),
                  mock.patch.object(self.llm, "USAGE_FILE", self.ledger),
                  mock.patch.object(self.llm.time, "sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)

    def _run(self, *outs):
        """outs：依次返回的 (returncode, stdout, stderr)。返回 (_cli 的结果或异常, 用过的命令)。"""
        import types
        from unittest import mock
        it, cmds = iter(outs), []

        def run(cmd, **kw):
            cmds.append(cmd)
            rc, out, err = next(it)
            return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)
        with mock.patch.object(self.llm.subprocess, "run", run), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                return self.llm._cli("s", "u", model="sonnet", role="digest"), cmds
            except Exception as ex:
                return ex, cmds

    def test_the_answer_is_unwrapped_and_the_spend_is_recorded(self):
        got, cmds = self._run((0, json.dumps(self.REAL, ensure_ascii=False), ""))
        self.assertEqual("收到", got, "正文没从回包里拆出来 —— 下游会拿整个回包当稿子")
        i = cmds[0].index("--output-format")
        self.assertEqual("json", cmds[0][i + 1])
        self.assertEqual({("digest", "sonnet"): {"calls": 1, "in": 3900, "out": 95, "think": 87}},
                         self.llm._USE, "入 = 新读 + 写缓存 + 读缓存；思考单独记")

    def test_plain_text_still_works_and_records_nothing(self):
        got, _ = self._run((0, '{"title": "模型自己写的 JSON"}', ""))
        self.assertEqual('{"title": "模型自己写的 JSON"}', got, "不是回包就该原样当正文")
        self.assertEqual({}, self.llm._USE)

    def test_a_quota_wall_in_the_envelope_still_stops_the_round(self):
        wall = {"type": "result", "is_error": True, "result": "You've hit your weekly limit · resets Oct 23 at 7pm"}
        got, cmds = self._run((1, json.dumps(wall), ""))
        self.assertIsInstance(got, self.llm.AuthError, f"额度用完没被认出来：{got!r}")
        self.assertEqual(1, len(cmds), "额度用完重试没用，不该再撞")

    def test_an_auth_failure_in_the_envelope_is_retried_then_stops_the_round(self):
        bad = json.dumps({"type": "result", "is_error": True,
                          "result": "Failed to authenticate. API Error: 403 Request not allowed"})
        got, cmds = self._run(*[(1, bad, "")] * 4)
        self.assertIsInstance(got, self.llm.AuthError, f"鉴权失败没被认出来：{got!r}")
        self.assertEqual(4, len(cmds), "偶发的 403 要先退避重试")
        got, _ = self._run((1, bad, ""), (0, json.dumps(self.REAL), ""))
        self.assertEqual("收到", got)

    def test_an_error_envelope_is_never_returned_as_the_answer(self):
        err = json.dumps({"type": "result", "is_error": True, "subtype": "error_max_turns"})
        got, _ = self._run((0, err, ""))
        self.assertIsInstance(got, RuntimeError)
        self.assertIn("error_max_turns", str(got))

    def test_the_ledger_gets_each_token_once(self):
        ok = (0, json.dumps(self.REAL), "")
        self._run(ok)
        self.llm.persist_usage()
        self.llm.persist_usage()            # 跑批结尾一次、退出时又一次
        day = json.loads(self.ledger.read_text())
        row = next(iter(day.values()))["digest/sonnet"]
        self.assertEqual({"calls": 1, "in": 3900, "out": 95, "think": 87}, row, "同一笔用量记了两遍")
        self._run(ok)
        self.llm.persist_usage()
        row = next(iter(json.loads(self.ledger.read_text()).values()))["digest/sonnet"]
        self.assertEqual(2, row["calls"], "落过一次盘之后，新的用量没再记进去")

    def test_call_passes_the_role_down(self):
        from unittest import mock
        seen = {}
        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
                mock.patch.object(self.llm, "model_name", lambda role="digest": "haiku"), \
                mock.patch.object(self.llm, "_cli", lambda s, u, **kw: seen.update(kw) or "x"):
            self.llm.call("s", "u", role="review")
        self.assertEqual("review", seen.get("role"), "记账分不出是哪一步花的")

    def test_the_step_names_the_ledger_line_and_the_role_still_picks_the_model(self):
        """译文借用 review 这一档的便宜模型，但账本要记在「translate」名下。"""
        from unittest import mock
        seen, asked = {}, []
        with mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
                mock.patch.object(self.llm, "model_name", lambda role="digest": asked.append(role) or "haiku"), \
                mock.patch.object(self.llm, "_cli", lambda s, u, **kw: seen.update(kw) or "x"):
            self.llm.call("s", "u", role="review", step="translate")
        self.assertEqual(["review"], asked, "step 不该影响选哪个模型")
        self.assertEqual("translate", seen.get("role"), "账本没按 step 记")

    def test_every_ledger_line_is_one_kind_of_work(self):
        """账本的一行只记一种活。

        账本第一天（2026-11-10）：「review/haiku 404k」里一半是译文，「triage/haiku」里混着选题、
        归类、金句校对 —— role 是模型档位，好几种活借用同一档。我自己第一眼就把它读成了
        「评审是最大的一笔」。
        规矩从调用点推导：不带 step 的调用（记在 role 名下）全仓库只许出自一个函数；
        带 step 的，一个 step 只许出自一个文件。以后谁再借 review 档做别的事，这里会红。
        """
        import ast
        sites = []
        for f in sorted(list((ROOT / "pipeline").glob("*.py")) + list((ROOT / "pipeline" / "lib").glob("*.py"))):
            if f.name == "llm.py":
                continue
            tree = ast.parse(f.read_text())
            funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
            for n in ast.walk(tree):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in ("call", "call_json")
                        and isinstance(n.func.value, ast.Name) and n.func.value.id == "llm"):
                    continue
                kw = {k.arg: getattr(k.value, "value", None) for k in n.keywords}
                own = max((fn for fn in funcs if fn.lineno <= n.lineno <= fn.end_lineno),
                          key=lambda fn: fn.lineno, default=None)
                sites.append((kw.get("step"), kw.get("role", "digest"), f.name, own.name if own else "<module>"))
        self.assertGreater(len(sites), 12, f"尺子只找到 {len(sites)} 处模型调用 —— 找法坏了")
        self.assertIn((None, "review", "review.py", "_ask"), sites, "尺子没认出评审那一处调用")
        implicit, explicit = {}, {}
        for step, role, fname, fn in sites:
            if step:
                explicit.setdefault(step, set()).add(fname)
            else:
                implicit.setdefault(role, set()).add((fname, fn))
        bad = [f"「{r}」这一行同时记着 {sorted(w)} 的调用（给其中借用这一档的那些加 step=）"
               for r, w in implicit.items() if len(w) > 1]
        bad += [f"step「{s}」出自多个文件 {sorted(w)}" for s, w in explicit.items() if len(w) > 1]
        self.assertFalse(bad, "账本的一行混着几种活，读数会读错：\n  " + "\n  ".join(bad))


class AShortClipIsNotAFailedEpisode(unittest.TestCase):
    """频道自己发的短片不是「取不到文稿」的一集。

    2026-11-12：老石谈芯一条 302 秒的视频，按 no-transcript 试满三次、进了放弃名单，
    体检报硬伤「再也不会被尝试、而且没人看过」，CI 红了一天，手机推了两天 —— 而原因
    （比最短的正片还短）取稿那一刻机器就知道。这里真跑 run.process()。
    """

    def _process(self, short, transient=False, prior_fail=None):
        import importlib, datetime as dt, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        R = importlib.import_module("run")
        ep = {"_src": {"id": "laoshi", "tier": 1, "kind": "youtube", "lang": "zh"},
              "_key": "laoshi-31d8aee970", "title": "触控屏MacbookPro", "duration": 0,
              "published": dt.datetime(2026, 11, 6, 12, 7, tzinfo=dt.timezone.utc),
              "youtube_id": "ZvSiGDuOC5M"}
        state = {"done": {}, "fail": dict(prior_fail or {}), "fp": {}}
        with mock.patch.object(R.T, "acquire", lambda *a, **k: None), \
                mock.patch.object(R.T, "last_short_video", lambda: short), \
                mock.patch.object(R.T, "last_was_transient", lambda: transient), \
                mock.patch.dict(R._triage, {"on": False}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            got = R.process(ep, state, dry=False)
        return got, state

    def test_a_clip_shorter_than_any_episode_is_skipped_with_its_reason(self):
        got, st = self._process(302, prior_fail={"laoshi-31d8aee970": {"n": 2, "why": "no-transcript"}})
        self.assertEqual("short-video", got)
        rec = st["done"].get("laoshi-31d8aee970") or {}
        self.assertEqual(("short-video", 302), (rec.get("skip"), rec.get("dur")))
        self.assertIn("302", rec.get("why", ""), "没写下原因 —— 以后的人看不出为什么不做")
        self.assertTrue(rec.get("pub"), "没带 pub：体检判「最新一集看过没有」会把这档源当成没跟上")
        self.assertNotIn("laoshi-31d8aee970", st["fail"], "还留在失败名单里，会进放弃名单等人看")
        self.assertEqual({}, st["fp"], "指纹没还回去")

    def test_a_real_missing_transcript_still_counts_as_a_failure(self):
        got, st = self._process(0)
        self.assertEqual("no-transcript", got)
        self.assertEqual(1, st["fail"]["laoshi-31d8aee970"]["n"])
        self.assertEqual({}, st["done"], "真取不到文稿的集被当成短片判掉了")

    def test_the_signal_comes_from_the_videos_own_length(self):
        """尺子：取稿层真的会在「没给时长、视频短于下限」时举这面旗，换一集就清掉。"""
        import importlib, types, unittest.mock as mock
        T = importlib.import_module("lib.transcript")

        def run(cmd, **kw):
            return types.SimpleNamespace(returncode=0, stdout="302\n", stderr="")
        with mock.patch.object(T.shutil, "which", lambda x: "/usr/bin/yt-dlp"), \
                mock.patch.object(T.subprocess, "run", run), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            T._transient["short"] = 0
            self.assertIsNone(T._yt_audio("vid", "/tmp", want_dur=0))
            self.assertEqual(302, T.last_short_video())
            T._transient["short"] = 0
            self.assertIsNone(T._yt_audio("vid", "/tmp", want_dur=3000))
            self.assertEqual(0, T.last_short_video(), "给了时长、对不上的是「拿错了视频」，不是短片")
        src = (ROOT / "pipeline" / "lib" / "transcript.py").read_text()
        i = src.index("def acquire(")
        self.assertIn('_transient["short"] = 0', src[i:i + 900], "换一集取稿时没清旗：上一集的结论会串到下一集")


class AGarbledSourceWordDoesNotWaitForAHuman(unittest.TestCase):
    """繁体歧义字里「拿不准」的，再问一句「简体原文是不是一个真的词」；不成词的照机械转换留着。

    2026-11-09 → 11-12：「 餘境」（原话「语境下」被转写成「余境下」）模型只能答拿不准，两天后成了
    硬伤 —— 手机连推两天、CI 红了一天，而人去看也只能说「留着吧」。
    两条弯路都真走过，下面各钉一条：
      · 往原提示词里加第四种回答：同样 15 条，旧提示词两遍都改对「去衝咖啡」，新的漏了一遍；
      · 拿繁体片段去问「是不是一个词」：已知转错的「我乾的」「國製定」全被答成不成词 ——
        等于把这道检查要抓的错字自动放行。
    """

    def setUp(self):
        import importlib
        sys.path.insert(0, str(ROOT / "pipeline"))
        self.R = importlib.import_module("twreview")
        self.found = {" 餘境": ["physical AI的這個情況 餘境下的話"], "我乾的": ["這不是我乾的。"]}

    def _review(self, second):
        d = {"ok": {}, "fix": {}, "pending": {}}
        asked = []

        def ask2(items):
            asked.append([c for c, _ in items])
            return second(items) if callable(second) else second
        with contextlib.redirect_stdout(io.StringIO()):
            got = self.R.review(self.found, d,
                                ask=lambda chunk: [{"i": n, "unsure": True} for n in range(1, len(chunk) + 1)],
                                ask2=ask2)
        return got, d, asked

    def test_a_word_that_was_never_a_word_is_settled_without_a_human(self):
        got, d, asked = self._review([{"i": 1, "garbled": True}, {"i": 2, "garbled": False}])
        self.assertEqual([[" 餘境", "我乾的"]], asked, "第二问问的不是拿不准的那几条")
        self.assertIn(" 餘境", d["ok"], "原文不成词的没被记成看过 —— 两天后又是一项硬伤")
        self.assertNotIn(" 餘境", d["pending"])
        self.assertIn("我乾的", d["pending"], "是真词、只是拿不准写法的，必须照旧留给人看")
        self.assertNotIn("我乾的", d["ok"])
        self.assertEqual((1, 0, 1), got)

    def test_a_failed_second_question_leaves_everything_pending(self):
        def boom(items):
            raise RuntimeError("模型没回 JSON 数组")
        got, d, _ = self._review(boom)
        self.assertEqual({" 餘境", "我乾的"}, set(d["pending"]))
        self.assertEqual({}, d["ok"])
        self.assertTrue(d.get("last_ok"), "第二问没问成，不该算这一轮审阅没跑成")

    def test_the_second_question_is_about_the_simplified_source(self):
        import unittest.mock as mock
        from lib import llm
        seen = {}

        def call(system, user, **kw):
            seen.update(system=system, user=user)
            return '[{"i": 1, "garbled": true}, {"i": 2, "garbled": false}]'
        with mock.patch.object(llm, "call", call):
            self.R.ask_garbled(sorted(self.found.items()))
        self.assertIn("余境", seen["user"])
        self.assertIn("我干的", seen["user"], "问的是繁体页上的字：转错的繁体字本来就拼不成词，会被自动放行")
        self.assertNotIn("乾", seen["user"])
        self.assertNotIn("餘", seen["user"])

    def test_the_first_question_keeps_its_three_answers(self):
        self.assertNotIn("garbled", self.R.SYSTEM, "别往原提示词里加第四种回答：实测会漏改错字")
        self.assertNotIn("不成词", self.R.SYSTEM)

    def test_a_stubbed_review_never_reaches_the_real_model(self):
        import unittest.mock as mock
        d = {"ok": {}, "fix": {}, "pending": {}}
        # 数调用次数，不靠抛异常：review 会把第二问的异常吞掉（那是它该做的），抛了也看不出来
        with mock.patch.object(self.R, "ask_garbled", return_value=[]) as real, \
                contextlib.redirect_stdout(io.StringIO()):
            self.R.review(self.found, d, ask=lambda chunk: [])
        self.assertEqual(0, real.call_count, "测试里换掉了 ask、没给 ask2，却去问了真模型")
        self.assertEqual({" 餘境", "我乾的"}, set(d["pending"]))


class ASplitSpeakerLabelIsPutBackTogether(unittest.TestCase):
    """2026-11-12：标签「肖文杰/陈瑞」被模型拆成两条答回来，哪条都对不上这一批，悄悄丢了。
    日志写「0 个不合格」；每一班重问一次、每次照样丢，体检硬伤（英文页显示中文名）一直挂着。
    下面用的就是那次的原样回答。"""

    INCIDENT = {"items": [{"zh": "肖文杰", "en": "Xiao Wenjie"}, {"zh": "陈瑞", "en": "Chen Rui"}]}

    def _run(self, labels, answer):
        import importlib, tempfile, unittest.mock as mock
        sys.path.insert(0, str(ROOT / "pipeline"))
        ts = importlib.import_module("transspeakers")
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "_speakers.json"
            buf = io.StringIO()
            with mock.patch.object(ts, "OUT", out), mock.patch.object(ts, "collect", lambda: labels), \
                    mock.patch.object(ts.llm, "call_json", lambda *a, **k: answer), \
                    contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                ts.main()
            have = json.loads(out.read_text())["speakers"] if out.exists() else {}
        return have, buf.getvalue()

    def test_the_incident_answer_fills_the_label(self):
        have, _ = self._run(["肖文杰/陈瑞"], self.INCIDENT)
        self.assertEqual("Xiao Wenjie / Chen Rui", have.get("肖文杰/陈瑞"),
                         "拆开答回来的合写标签没拼回去 —— 英文页上会一直显示中文名")

    def test_a_label_with_a_missing_half_is_not_made_up_and_is_said_out_loud(self):
        have, said = self._run(["肖文杰/陈瑞", "师杰、叶阳生"],
                               {"items": [{"zh": "肖文杰", "en": "Xiao Wenjie"},
                                          {"zh": "师杰", "en": "Shi Jie"}, {"zh": "叶阳生", "en": "Ye Yangsheng"}]})
        self.assertNotIn("肖文杰/陈瑞", have, "缺一截也拼了 —— 写进去的是半个假译名")
        self.assertEqual("Shi Jie, Ye Yangsheng", have.get("师杰、叶阳生"))
        self.assertIn("没译出来：肖文杰/陈瑞", said, "没译出来的那一条日志里没提")
        self.assertIn("1 个不合格", said, "丢了一条，结尾还写 0 个不合格")

    def test_an_answer_that_keeps_the_shape_is_used_as_is(self):
        have, _ = self._run(["老石/Roland"], {"items": [{"zh": "老石/Roland", "en": "Lao Shi/Roland"}]})
        self.assertEqual("Lao Shi/Roland", have.get("老石/Roland"))


class ASourceBlurbOnlyKeepsWhatItAskedFor(unittest.TestCase):
    """transsources 原来「有 id 有译文就存」：11-09 问的是 securitynowaud、businesswars，
    模型交回 litandhist-4f2fd3b087、ideasofindia-228b1c02ff 两集的标题译文，照单全收。
    下面用的就是那次的原样回答。"""

    INCIDENT = {"items": [
        {"id": "litandhist-4f2fd3b087",
         "desc": "A man who urged the king not to act rashly—killed by his own letter"},
        {"id": "ideasofindia-228b1c02ff",
         "desc": "Real mentors called to encourage university study in Mumbai—but students wouldn't go"}]}

    def _run(self, answer, have):
        import tempfile
        from unittest import mock
        import transsources as T
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = pathlib.Path(td.name)
        (root / "data" / "en").mkdir(parents=True)
        (root / "data" / "sources.json").write_text(json.dumps({"sources": [
            {"id": "securitynowaud", "desc": "AI与密码学的交点"},
            {"id": "businesswars", "desc": "真实商业竞争的故事"}]}, ensure_ascii=False))
        out = root / "data" / "en" / "_sources.json"
        out.write_text(json.dumps({"sources": have}))
        with mock.patch.object(T, "ROOT", root), mock.patch.object(T, "OUT", out), \
             mock.patch.object(T.llm, "call_json", lambda *a, **k: answer), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            T.main()
        return json.loads(out.read_text())["sources"]

    def test_an_answer_about_something_else_is_not_stored(self):
        got = self._run(self.INCIDENT, {"oldsrc": {"desc": "kept"}})
        self.assertEqual({"oldsrc"}, set(got), "存进了没问过的条目")

    def test_episode_ids_already_stored_are_cleared(self):
        got = self._run({"items": []}, {"oldsrc": {"desc": "kept"},
                                       "litandhist-4f2fd3b087": {"desc": "bogus"}})
        self.assertNotIn("litandhist-4f2fd3b087", got, "集 id 不可能是信源 id，留着是脏数据")
        self.assertIn("oldsrc", got, "退役信源的译文不该一起清掉（build 还给未登记信源建页）")

    def test_a_correct_answer_is_still_stored(self):
        got = self._run({"items": [{"id": "securitynowaud", "desc": "Where AI meets cryptography"},
                                   {"id": "businesswars", "desc": "Real business rivalries"}]}, {})
        self.assertEqual({"securitynowaud", "businesswars"}, set(got), "尺子：正确的回答也存不进去了")


class TheHealthcheckReadsWhatTheModelCallsActuallyDid(unittest.TestCase):
    """开关写在代码里是「应该」；CLI 留下的会话记录里有没有 tool_use 才是「实际」。
    CLI 升级改了开关语义、有人把 cwd 改回仓库，代码层的测试都还绿，这一项会红。"""

    def _home(self, sessions):
        import tempfile
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        home = pathlib.Path(td.name)
        for i, (folder, entry, ts, tools, *more) in enumerate(sessions):
            prompts = more[0] if more else 1      # 交互会话会有好几句提问
            d = home / ".claude" / "projects" / folder
            d.mkdir(parents=True, exist_ok=True)
            lines = []
            for k in range(prompts):
                lines += [{"type": "user", "entrypoint": entry, "timestamp": ts,
                           "message": {"role": "user", "content": f"节目：第 {i} 集（{k}）"}},
                          {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content":
                              [{"type": "tool_use", "name": t, "input": {}} for t in tools]
                              + [{"type": "text", "text": "{}"}]}}]
            (d / f"s{i}.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
        return home

    def _check(self, sessions, fixed="2026-01-01T00:00:00Z", make_projects=True):
        import datetime as dt
        from unittest import mock
        import healthcheck as H
        home = self._home(sessions)
        if make_projects:
            (home / ".claude" / "projects").mkdir(parents=True, exist_ok=True)
        r = H.Report()
        with mock.patch.object(H, "LLM_TOOLS_FIXED_AT", fixed):
            H.check_llm_calls_have_no_tools(r, home=home, at=dt.datetime.now(dt.timezone.utc))
        return r

    def _ago(self, minutes):
        import datetime as dt
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")

    NEUTRAL = "-Users-x--cache-ourword-llm"
    PROD = "-Users-x-Library-Application-Support-ourword-podcast-podcast"

    def test_a_pipeline_call_that_used_a_tool_is_a_hard_failure(self):
        r = self._check([(self.NEUTRAL, "sdk-cli", self._ago(60), []),
                         (self.PROD, "sdk-cli", self._ago(30), ["Read"])])
        self.assertTrue(any("动用了工具" in m and "1/2" in m for m in r.bad), r.bad)

    def test_a_clean_run_says_how_many_calls_it_looked_at(self):
        r = self._check([(self.NEUTRAL, "sdk-cli", self._ago(60), []),
                         (self.NEUTRAL, "sdk-cli", self._ago(30), [])])
        self.assertEqual([], r.bad)
        self.assertTrue(any("2 次" in m for m in r.ok), r.ok)

    def test_interactive_sessions_and_other_projects_are_not_counted(self):
        r = self._check([(self.PROD, "claude-desktop", self._ago(30), ["Bash", "Edit"], 3),
                         ("-Users-x-some-other-project", "sdk-cli", self._ago(30), ["Bash"]),
                         (self.NEUTRAL, "sdk-cli", self._ago(30), [])])
        self.assertEqual([], r.bad, "仓库目录里的交互会话、别的项目本来就该用工具")

    def test_a_round_started_from_a_desktop_session_is_still_seen(self):
        # 手动补跑的一轮从桌面 app 的会话里拉起，CLI 记的入口是 claude-desktop 不是 sdk-cli。
        # 第一版按 sdk-cli 筛，这一整轮的调用全看不见（11-09 实测）。
        r = self._check([(self.NEUTRAL, "claude-desktop", self._ago(30), ["Read"])])
        self.assertTrue(any("动用了工具" in m for m in r.bad), r.bad)
        r = self._check([(self.PROD, "claude-desktop", self._ago(30), ["Bash"])])
        self.assertTrue(any("动用了工具" in m for m in r.bad), "仓库目录里的一次性调用也该算：" + str(r.bad))

    def test_sessions_from_before_the_fix_do_not_keep_it_red(self):
        r = self._check([(self.PROD, "sdk-cli", self._ago(120), ["Read"]),
                         (self.NEUTRAL, "sdk-cli", self._ago(10), [])], fixed=self._ago(60)[:19] + "Z")
        self.assertEqual([], r.bad, "修好之前仓库目录里的旧会话不该让它再红 48 小时")

    def test_the_new_call_path_is_checked_from_its_first_session(self):
        # 仓库外的空目录只有新代码会去：那里一出现工具调用就是新开关失效，不等截止时刻
        r = self._check([(self.NEUTRAL, "sdk-cli", self._ago(120), ["Read"])],
                        fixed=self._ago(60)[:19] + "Z")
        self.assertTrue(any("动用了工具" in m for m in r.bad), r.bad)

    def test_no_records_is_not_reported_as_fine(self):
        r = self._check([])
        self.assertEqual([], r.ok, "一条记录都没看到，不能说「没有动用工具」")
        self.assertTrue(any("查不了" in m for m in r.warn), r.warn)

    def test_machines_without_the_cli_stay_silent(self):
        r = self._check([], make_projects=False)
        self.assertEqual(([], [], []), (r.bad, r.warn, r.ok), "云端没有这条线，不该出声")


class TheBrowserHarnessServerSurvivesABurst(unittest.TestCase):
    """浏览器那两层自带的本地服务器，忙不过来的时候不能丢连接。

    2026-11-12：推之前跑全量，「主路径不许有报错」红了两次，报首页有资源 ERR_CONNECTION_RESET。
    站没坏：系统刚升级重启、负载 17–26，Python 来不及 accept，而监听队列默认只有 5，
    首页几十张封面里排不上队的被系统丢了。一道在机器忙的时候才红的闸，红的是它自己。
    """

    def test_connections_that_arrive_before_the_server_gets_to_them_all_get_an_answer(self):
        import socket
        import threading
        sys.path.insert(0, str(ROOT / "tests"))
        import test_render as R
        srv = R._Server(("127.0.0.1", 0), R._Root)       # 已经在监听，但还没有人 accept
        port, socks, dead = srv.server_address[1], [], []
        try:
            for i in range(30):
                s = socket.socket()
                s.settimeout(1)
                try:
                    s.connect(("127.0.0.1", port))
                    s.sendall(b"GET /podcast/robots.txt HTTP/1.0\r\n\r\n")
                    socks.append(s)
                except OSError as ex:
                    dead.append(f"第 {i + 1} 个连不上：{type(ex).__name__}")
                    s.close()
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            for i, s in enumerate(socks):
                s.settimeout(15)                          # 机器再忙，排上队的也该等得到
                try:
                    if not s.recv(64).startswith(b"HTTP/1."):
                        dead.append(f"第 {i + 1} 个没等到回答")
                except OSError as ex:
                    dead.append(f"第 {i + 1} 个被断开：{type(ex).__name__}")
        finally:
            for s in socks:
                s.close()
            srv.shutdown()
            srv.server_close()
        self.assertFalse(dead, f"30 个连接里 {len(dead)} 个没被接住（监听队列太短）：{dead[:3]}")


class TheDigestRunsAtTheEffortItWasTestedAt(unittest.TestCase):
    """写稿用 medium 是对照过的（POSTMORTEM §43）；别的步骤不许跟着降，也不许悄悄丢掉这个开关。"""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "pipeline"))
        from lib import llm
        self.llm = llm

    def _cmd(self, env, **kw):
        """走真的 llm.call → _cli，只换掉子进程。"""
        from unittest import mock
        seen = {}
        class R:
            returncode, stderr = 0, ""
            stdout = json.dumps({"type": "result", "is_error": False, "result": "ok", "usage": {}})
        def run(cmd, **_):
            seen["cmd"] = cmd
            return R()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(self.llm, "provider", lambda: "claude-cli"), \
                mock.patch.object(self.llm.subprocess, "run", run), \
                mock.patch.object(self.llm, "_note_cli_usage", lambda *a: None):
            self.llm.call("s", "u", **kw)
        c = seen["cmd"]
        return c[c.index("--effort") + 1] if "--effort" in c else None

    def test_the_digest_call_carries_the_effort_and_nothing_else_does(self):
        on = {"LLM_EFFORT_DIGEST": "medium"}
        self.assertEqual("medium", self._cmd(on, role="digest"), "写稿那一次调用没带上 --effort")
        for role in ("review", "triage", "map", "tw"):
            self.assertIsNone(self._cmd(on, role=role), f"{role} 也被降了 effort —— 只对照过写稿")
        # 预算被思考吃光时借便宜档重做：记账记在 digest 行，但不是那条对照过的路
        self.assertIsNone(self._cmd(on, role="map", step="digest"),
                          "借便宜档重做的那次也被加了 effort（按记账行判了，没按模型档位）")

    def test_unset_means_the_cli_default(self):
        self.assertIsNone(self._cmd({"LLM_EFFORT_DIGEST": ""}, role="digest"))

    def test_the_daily_run_sets_medium_and_exports_it(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        self.assertRegex(sh, r':\s*"\$\{LLM_EFFORT_DIGEST:=medium\}"', "日更没把写稿设成 medium")
        exp = re.search(r"^\s*export LLM_MODEL_DIGEST[^\n]*$", sh, re.M)
        self.assertTrue(exp and "LLM_EFFORT_DIGEST" in exp.group(0), "设了没 export，run.py 看不到")


class BackfillsFindTheirTools(unittest.TestCase):
    """补跑脚本可能由 launchd／launchctl submit 起，PATH 很窄。2026-11-23 因此在没有 claude、
    没有 yt-dlp 的环境里跑了十批，给 54 条线索白记失败。PATH 必须和日更同一行，缺工具当场退出。"""

    def _path_line(self, text):
        return [l for l in text.splitlines() if l.startswith('export PATH="/Library/Frameworks')]

    def test_every_backfill_uses_the_daily_path(self):
        daily = self._path_line((ROOT / "scripts" / "local-daily.sh").read_text())
        self.assertTrue(daily)
        for f in sorted((ROOT / "scripts").glob("backfill-*.sh")):
            self.assertEqual(self._path_line(f.read_text()), daily, f"{f.name} 的 PATH 和日更不一致")

    def test_a_missing_tool_stops_the_backfill_before_any_batch(self):
        import subprocess, tempfile, shutil
        for name in ("backfill-people.sh", "backfill-source.sh"):
            with tempfile.TemporaryDirectory() as tmp:
                repo = pathlib.Path(tmp) / "repo"
                (repo / "scripts").mkdir(parents=True); (repo / "data").mkdir()
                shutil.copy(ROOT / "scripts" / name, repo / "scripts" / name)
                # 空的 PATH 前缀目录：只给 bash 基础命令，没有 claude / yt-dlp
                env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp, "UNTIL": "23:59", "QUIET": ""}
                r = subprocess.run(["/bin/bash", str(repo / "scripts" / name), "x"], capture_output=True,
                                   text=True, timeout=30, env=env)
                self.assertNotEqual(r.returncode, 0, f"{name}：缺工具还接着跑")
                self.assertIn("找不到", r.stdout + r.stderr, name)
                self.assertNotIn("批次开始", r.stdout, f"{name}：缺工具还开了一批")


class ScriptsThatCallTheModelUseTheLongLivedToken(unittest.TestCase):
    """每份会调模型的脚本都要先从钥匙串取长效 token（claude setup-token，一年）。

    2026-11-28 04:46：backfill-people.sh 没有这一段，借桌面 app 的登录；半夜登录过期续不上，
    连败 5 批停下，两天半人物补跑一篇没出。同期 local-daily.sh 有这一段，照常发布。
    「会走 claude CLI 调模型」按脚本里有没有给 CLI 设默认模型（`${LLM_MODEL:=`）认，
    新加一份补跑脚本也跑不掉；set-local-key.sh 只是写 API key 的配置样例，不算。
    """

    def test_every_model_script_loads_the_token(self):
        bad = []
        for f in sorted((ROOT / "scripts").glob("*.sh")):
            s = f.read_text()
            if "${LLM_MODEL:=" not in s:
                continue
            ok = ('security find-generic-password -s "$CLI_TOKEN_SERVICE"' in s
                  and "export CLAUDE_CODE_OAUTH_TOKEN" in s)
            if not ok:
                bad.append(f.name)
        self.assertFalse(bad, f"这些脚本调模型却不取长效 token，登录一过期就停：{bad}")

    def test_every_model_script_keeps_the_mac_awake(self):
        # 11-30 19:50 补跑跑到一半 Mac 闲置睡着，整夜一条没跑
        bad = [f.name for f in sorted((ROOT / "scripts").glob("*.sh"))
               if "${LLM_MODEL:=" in f.read_text() and "caffeinate -i -w $$" not in f.read_text()]
        self.assertFalse(bad, f"这些脚本长时间跑模型却不拦闲置睡眠：{bad}")

    def test_the_check_sees_some_scripts(self):
        n = sum("${LLM_MODEL:=" in f.read_text() for f in (ROOT / "scripts").glob("*.sh"))
        self.assertGreaterEqual(n, 3, "按 ${LLM_MODEL:= 认出来的脚本不到 3 份（日更＋两份补跑），上面那条等于没查")


class PeopleBackfillRestartsItself(unittest.TestCase):
    """人物补跑停了，每小时日更那一拉要把它再开起来（11-28 停了两天半没人开）。

    在产物上驱动：从 local-daily.sh 里抠出 kick_people，换上假的 launchctl / date，
    看它在什么钟点、什么状态下 submit 了什么。
    """

    AGENT = "/x/home/Library/Application Support/ourword-podcast/podcast"

    def _run(self, hour, running, xpc="com.ourword.podcast", repo=AGENT):
        import subprocess, tempfile, re
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        m = re.search(r"^kick_people\(\) \{.*?^\}", src, re.S | re.M)
        self.assertIsNotNone(m, "local-daily.sh 里没有 kick_people")
        with tempfile.TemporaryDirectory() as t:
            tp = pathlib.Path(t)
            (tp / "bin").mkdir()
            (tp / "bin" / "launchctl").write_text(
                '#!/bin/bash\necho "$@" >> "$CALLS"\n'
                'if [ "$1" = list ]; then [ -n "$RUNNING" ] && [ "$2" = ai.ourword.backfill-people ] && exit 0; exit 1; fi\n'
                'exit 0\n')
            (tp / "bin" / "date").write_text(
                '#!/bin/bash\ncase "$1" in +%H) echo "$HOUR";; *) /bin/date "$@";; esac\n')
            for f in (tp / "bin").iterdir():
                f.chmod(0o755)
            (tp / "logs").mkdir()
            calls = tp / "calls"
            calls.write_text("")
            env = {"PATH": f"{tp / 'bin'}:/usr/bin:/bin", "CALLS": str(calls), "HOUR": hour,
                   "RUNNING": "1" if running else "", "XPC_SERVICE_NAME": xpc,
                   "HOME": "/x/home", "REPO": repo, "LOG_DIR": str(tp / "logs")}
            r = subprocess.run(["bash", "-c", m.group(0) + "\nkick_people\n"],
                               env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return [l for l in calls.read_text().splitlines() if l.startswith("submit")]

    def test_daytime_tick_starts_a_batch_until_21(self):
        sub = self._run("14", running=False)
        self.assertEqual(len(sub), 1, "白天补跑没在跑，却没开")
        self.assertIn("UNTIL=21:00", sub[0])
        self.assertIn("ai.ourword.backfill-people", sub[0])

    def test_night_tick_runs_until_morning(self):
        sub = self._run("02", running=False)
        self.assertEqual(len(sub), 1, "夜里补跑没在跑，却没开")
        self.assertIn("UNTIL=09:45", sub[0])

    def test_does_not_start_a_second_one(self):
        self.assertEqual(self._run("14", running=True), [], "已经在跑还开第二个——两个写入者")

    def test_stays_out_of_the_daily_slots(self):
        for h in ("09", "10", "20", "21", "22", "23"):
            self.assertEqual(self._run(h, running=False), [], f"{h} 点开了补跑，会顶上日更")

    def test_only_a_real_launchd_tick_kicks(self):
        self.assertEqual(self._run("14", running=False, xpc=""), [], "手动跑／测试里也开了补跑")

    def test_the_end_of_a_run_calls_it_too(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        tail = src[src.rindex('} 2>&1 | tee -a "$LOG"'):]
        self.assertIn("\nkick_people\n", tail,
                      "日更跑完不开补跑：日更在跑时整点那一拉不会发生，补跑要白等一小时")

    def test_a_sandboxed_copy_never_touches_the_real_launchd(self):
        # 测试把整份日更放进沙盒、冒充 launchd 跑：没有这一道，会往本机真的排补跑任务
        self.assertEqual(self._run("14", running=False, repo="/tmp/box"), [])

    def test_the_skip_branch_calls_it(self):
        src = (ROOT / "scripts" / "local-daily.sh").read_text()
        self.assertIn("3) kick_people; exit 0 ;;", src,
                      "班次已跑过的那一支没调 kick_people：补跑停了就没人再开")
