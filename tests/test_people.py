"""人物频道（pipeline/people.py + build.py 的人物页）。

测的是会骗人的那几处：
  · 归属：提到一次不算本人出场；「转述某人」不算；同姓的别人（Greg Jensen）不算；
  · 补库：失败的线索不许每轮重排到最前面重付钱；事件日不能被上传日顶掉；
  · 产物：盘上的 people/ 和数据现算的结果一致，首页挂着入口（不挂就是孤儿页），sitemap 里有。
"""
import datetime as dt
import json
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))

import people as P  # noqa: E402

MUSK = {"id": "musk", "zh": "马斯克", "en": "Elon Musk", "aliases": ["Elon Musk", "马斯克"],
        "videos": [{"yt": "AAAAAAAAAAA", "d": "2026-10-21", "ch": "Some Channel"}]}
JENSEN = {"id": "jensen", "zh": "黄仁勋", "en": "Jensen Huang",
          "aliases": ["Jensen Huang", "黄仁勋"], "videos": []}


def ep(slug, spk=(), yt=None):
    return {"slug": slug, "youtube_id": yt,
            "digest": {"quotes": [{"spk": s} for s in spk], "points": []}}


class WhoCountsAsSpeaking(unittest.TestCase):
    def test_lead_list_hit_counts_even_without_speaker_tags(self):
        m = P.members([ep("a", yt="AAAAAAAAAAA")], [MUSK])
        self.assertEqual([x["slug"] for x in m["musk"]], ["a"])

    def test_enough_own_lines_count(self):
        m = P.members([ep("a", ["Elon Musk"] * P.PEER_MIN)], [MUSK])
        self.assertEqual(len(m["musk"]), 1)

    def test_a_mention_is_not_an_appearance(self):
        # Hard Fork 那集讨论黄仁勋，归给他的只有 1 条
        m = P.members([ep("a", ["Jensen Huang"] + ["Kevin Roose"] * 10)], [JENSEN])
        self.assertEqual(m["jensen"], [])

    def test_paraphrase_is_not_the_person_talking(self):
        m = P.members([ep("a", ["Nathan Lambert（转述Jensen Huang）"] * 5)], [JENSEN])
        self.assertEqual(m["jensen"], [])

    def test_another_person_with_the_same_surname_is_not_him(self):
        # 实测：Odd Lots 里 16 条「Greg Jensen」被裸的 "jensen" 命中
        m = P.members([ep("a", ["Greg Jensen"] * 16)], [JENSEN])
        self.assertEqual(m["jensen"], [])

    def test_order_follows_the_input(self):
        eps = [ep(s, yt="AAAAAAAAAAA" if s == "x" else None, spk=["Elon Musk"] * 3)
               for s in ("x", "y", "z")]
        self.assertEqual([x["slug"] for x in P.members(eps, [MUSK])["musk"]], ["x", "y", "z"])


class FailedLeadsDoNotEatEveryRound(unittest.TestCase):
    T = dt.date(2026, 11, 18)

    def test_untried_is_ok(self):
        self.assertTrue(P.retry_ok(None, self.T))

    def test_recent_failure_waits(self):
        self.assertFalse(P.retry_ok({"n": 1, "at": "2026-11-15T00:00:00Z"}, self.T))

    def test_old_failure_gets_another_go(self):
        self.assertTrue(P.retry_ok({"n": 1, "at": "2026-11-01T00:00:00Z"}, self.T))

    def test_gives_up_after_max_tries(self):
        self.assertFalse(P.retry_ok({"n": 2, "soft": 1, "at": "2026-01-01T00:00:00Z"}, self.T))

    def test_too_long_is_not_retried(self):
        self.assertFalse(P.retry_ok({"n": 0, "why": "too-long", "at": "2026-01-01"}, self.T))


class PendingQueue(unittest.TestCase):
    def setUp(self):
        import run as R
        self.R = R
        self.a = {"id": "a", "zh": "甲", "aliases": [], "videos": [
            {"yt": "a1", "d": "2026-01-01", "ch": "X"}, {"yt": "a2", "d": "2026-06-01", "ch": "X"},
            {"yt": "a3", "d": "2026-03-01", "ch": "X"}]}
        self.b = {"id": "b", "zh": "乙", "aliases": [], "videos": [
            {"yt": "b1", "d": "2025-01-01", "ch": "Y"}]}

    def key(self, p, yt):
        return self.R.eid(P.channel_source("X" if p is self.a else "Y", p, [])["id"], yt)

    def test_newest_first_and_people_take_turns(self):
        q = P.pending({"people": [self.a, self.b]}, {"done": {}, "fail": {}}, set())
        self.assertEqual([v["yt"] for _, v in q], ["a2", "b1", "a3", "a1"])

    def test_done_published_and_recently_failed_are_skipped(self):
        from lib import triage
        st = {"done": {self.key(self.a, "a2"): {"skip": "off-brief",
                                                "rubric": triage.rubric_id({"rubric": "people"})}},
              "fail": {self.key(self.a, "a3"): {"n": 1, "at": dt.date.today().isoformat()}}}
        q = P.pending({"people": [self.a, self.b]}, st, {"b1"})
        self.assertEqual([v["yt"] for _, v in q], ["a1"])


class PeopleUseTheirOwnRubric(unittest.TestCase):
    """用户 11-18：人物视频的标准是「有没有值得学习的信息和内容」，和普通播客不同。"""

    def test_every_people_source_uses_the_people_rubric_and_the_score_gate(self):
        import run as R
        reg = [{"id": "allin", "name": "All-In Podcast", "tier": 1, "kind": "rss"}]
        for s in (P.channel_source("All-In Podcast", MUSK, reg),
                  P.channel_source("Unknown Channel", MUSK, reg)):
            self.assertEqual(s["rubric"], "people")
            # tier 1/2 只拦广告、不看分 —— 那样这把尺子就形同虚设
            self.assertNotIn(s["tier"], R.NO_FILTER_TIERS)
            self.assertEqual(s["kind"], "youtube")       # 选题要喂字幕样本
            self.assertIn("Elon Musk", s["person"])
        self.assertEqual(reg[0]["tier"], 1, "登记信源本身不许被改")

    def test_triage_picks_the_rubric_by_source(self):
        from lib import triage
        self.assertIs(triage._system_for({"rubric": "people"}), triage.PEOPLE_SYSTEM)
        self.assertIs(triage._system_for({"id": "x"}), triage.SYSTEM)
        self.assertNotEqual(triage.rubric_id({"rubric": "people"}), triage.rubric_id())

    def test_the_regular_rubric_fingerprint_did_not_move(self):
        # 改了 SYSTEM 的指纹 = 账本里几百条「不做」全部重开、重付一遍选题钱
        from lib import triage
        self.assertEqual(triage.rubric_id(), "3960d9cba5")

    def test_a_skip_judged_by_an_old_people_rubric_is_reopened(self):
        import run as R
        from lib import triage
        a = {"id": "a", "zh": "甲", "aliases": [], "videos": [{"yt": "a1", "d": "2026-01-01", "ch": "X"}]}
        key = R.eid(P.channel_source("X", a, [])["id"], "a1")
        old = {"done": {key: {"skip": "off-brief", "rubric": "oldoldold0"}}, "fail": {}}
        cur = {"done": {key: {"skip": "off-brief", "rubric": triage.rubric_id({"rubric": "people"})}},
               "fail": {}}
        self.assertEqual(len(P.pending({"people": [a]}, old, set())), 1)
        self.assertEqual(len(P.pending({"people": [a]}, cur, set())), 0)


class ReuploadLeads(unittest.TestCase):
    """用户 11-18：「搬运的里面有价值的长视频也需要」。"""

    def row(self, i, tier="officiel", sec=3600, d="2026-01-01", k="interview"):
        return {"p": "yt", "id": f"{i:011d}", "tier": tier, "sec": sec, "d": d, "k": k,
                "t": "x", "ch": "c", "quotes": ["对方的编辑成果"]}

    def test_long_reuploads_are_kept_and_marked(self):
        got = P.pick([self.row(1, tier="réupload", sec=P.MIN_SECS_REUPLOAD)])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["re"], 1)
        self.assertNotIn("quotes", got[0])

    def test_short_reuploads_are_dropped_but_short_officials_are_not(self):
        sec = P.MIN_SECS_REUPLOAD - 60
        self.assertEqual(P.pick([self.row(1, tier="réupload", sec=sec)]), [])
        self.assertEqual(len(P.pick([self.row(2, sec=sec)])), 1)

    def test_a_reupload_of_an_official_talk_is_dropped(self):
        got = P.pick([self.row(1, tier="réupload", sec=3610), self.row(2, sec=3600)])
        self.assertEqual([x["yt"] for x in got], ["00000000002"])

    def test_the_same_day_but_a_different_talk_is_kept(self):
        got = P.pick([self.row(1, tier="réupload", sec=1800), self.row(2, sec=3600)])
        self.assertEqual(len(got), 2)

    def test_officials_go_first_then_newest(self):
        vs = [{"yt": "r_new", "d": "2026-10-01", "re": 1}, {"yt": "o_old", "d": "2020-01-01"},
              {"yt": "o_new", "d": "2026-01-01"}]
        self.assertEqual([v["yt"] for v in P.order(vs)], ["o_new", "o_old", "r_new"])

    def test_likely_keepers_go_before_launch_events(self):
        # 12-01 量的通过率：对谈 ~35%，普通演讲 23%，发布会／直播 14%——好稿先上站
        vs = [{"yt": "live", "t": "LIVE: Jensen Huang keynote at GTC", "k": "interview", "d": "2026-06-01"},
              {"yt": "talk", "t": "A talk at Stanford", "k": "presentation", "d": "2026-05-01"},
              {"yt": "chat", "t": "Elon Musk in conversation", "k": "interview", "d": "2019-01-01"},
              {"yt": "chat_re", "t": "Another chat", "k": "conference", "d": "2025-01-01", "re": 1}]
        self.assertEqual([v["yt"] for v in P.order(vs)], ["chat", "chat_re", "talk", "live"])


class EventDateNotUploadDate(unittest.TestCase):
    def test_full_lead_date_wins(self):
        self.assertEqual(P.event_date("2011-06-07", "2012-02-02"), "2011-06-07")

    def test_month_only_lead_uses_upload_inside_that_month(self):
        self.assertEqual(P.event_date("2026-11", "2026-11-10"), "2026-11-10")

    def test_month_only_lead_ignores_a_later_upload(self):
        self.assertEqual(P.event_date("1996-05", "2012-02-02"), "1996-05-01")

    def test_year_only(self):
        self.assertEqual(P.event_date("1980", ""), "1980-01-01")


class ChannelAttribution(unittest.TestCase):
    def test_registered_show_keeps_its_own_page(self):
        reg = [{"id": "allin", "name": "All-In Podcast", "zh": "All-In"}]
        self.assertEqual(P.channel_source("All-In Podcast", MUSK, reg)["id"], "allin")

    def test_unregistered_channel_gets_a_page_but_no_feed(self):
        s = P.channel_source("The Builders with Walter Isaacson", MUSK, [])
        self.assertEqual(s["id"], "ch-the-builders-with-walter-isaacson")
        self.assertNotIn("feed", s)
        self.assertTrue(s["residential"])


class LeadsCarryFactsOnly(unittest.TestCase):
    """线索表只许有事实字段。对方的语录、译文、文稿、主题标注是对方的编辑成果，不进本站仓库。"""

    def test_only_fact_fields(self):
        blob = P.load()
        allowed = {"yt", "t", "ch", "d", "sec", "k", "re"}
        for p in blob["people"]:
            for v in p.get("videos") or []:
                self.assertLessEqual(set(v), allowed, f"{p['id']} {v.get('yt')} 多了字段")
                self.assertRegex(v["yt"], r"^[\w-]{11}$")

    def test_credit_is_shown(self):
        self.assertTrue(P.load().get("credit", {}).get("url"))


class BuiltPeoplePages(unittest.TestCase):
    """盘上的产物和数据现算的一致（仓库里提交的是构建结果，CI 也会再构建一次比对）。"""

    @classmethod
    def setUpClass(cls):
        eps = [json.loads(f.read_text()) for f in (ROOT / "data" / "episodes").glob("*.json")]
        cls.rows = [(p["id"], len(r)) for p, r in
                    zip(P.load()["people"], P.members(eps, P.load()["people"]).values()) if r]

    def test_every_person_with_reads_has_a_page_and_no_extra_pages(self):
        want = {pid for pid, _ in self.rows}
        d = ROOT / "people"
        have = {x.name for x in d.iterdir() if x.is_dir()} if d.exists() else set()
        self.assertEqual(have, want)

    def test_home_links_every_person_page(self):
        home = (ROOT / "index.html").read_text()
        for pid, n in self.rows:
            m = re.search(rf'href="/podcast/people/{pid}/">[^<]+<span class="n">(\d+)</span>', home)
            self.assertIsNotNone(m, f"首页没有 {pid} 的入口")
            self.assertEqual(int(m.group(1)), n, f"首页上 {pid} 的篇数和数据对不上")

    def test_person_page_lists_exactly_its_reads(self):
        for pid, n in self.rows:
            html = (ROOT / "people" / pid / "index.html").read_text()
            # 只数卡片本身：class="card" 或 "card hero"；card-body / card-foot 是卡片里的块
            self.assertEqual(len(re.findall(r'class="card(?:"| )', html)), n, pid)

    def test_sitemap_has_the_people_pages(self):
        sm = (ROOT / "sitemap.xml").read_text()
        for pid, _ in self.rows:
            self.assertIn(f"/podcast/people/{pid}/</loc>", sm)


class DailyRunWiring(unittest.TestCase):
    def test_people_step_runs_after_catchup_and_before_the_build(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        i_catch = sh.find("pipeline/run.py --catchup")
        i_people = sh.find("pipeline/people.py --next")
        i_build = sh.find("python3 pipeline/build.py\n", i_catch)
        self.assertTrue(0 < i_catch < i_people < i_build, (i_catch, i_people, i_build))

    def test_people_step_is_skipped_for_a_manual_single_source_run(self):
        sh = (ROOT / "scripts" / "local-daily.sh").read_text()
        block = sh[sh.find('PEOPLE_LIMIT:=4'):][:400]
        self.assertIn('[ -z "$ONLY" ]', block)


class ThrottleIsNotTheVideosFault(unittest.TestCase):
    """11-19 第一轮：12 条里 4 条栽在 YouTube 限流。限流不该让好视频永久出局。"""
    T = dt.date(2026, 11, 19)

    def test_transient_failure_waits_two_days_not_seven(self):
        f = {"n": 0, "soft": 1, "why": "transcript-transient", "at": "2026-11-18T00:00:00Z"}
        self.assertFalse(P.retry_ok(f, self.T))
        self.assertTrue(P.retry_ok(dict(f, at="2026-11-17T00:00:00Z"), self.T))

    def test_three_throttles_do_not_kill_a_lead(self):
        f = {"n": 0, "soft": 3, "why": "triage-unreliable", "at": "2026-11-01T00:00:00Z"}
        self.assertTrue(P.retry_ok(f, self.T))

    def test_but_endless_throttles_eventually_stop(self):
        f = {"n": 0, "soft": P.TRANSIENT_MAX, "why": "triage-unreliable", "at": "2026-01-01"}
        self.assertFalse(P.retry_ok(f, self.T))

    def test_hard_failures_still_give_up_at_three(self):
        f = {"n": 3, "soft": 0, "why": "transcript-transient", "at": "2026-01-01"}
        self.assertFalse(P.retry_ok(f, self.T))

    def test_only_this_rounds_records_count_toward_the_streak(self):
        st = {"fail": {"k": {"why": "transcript-transient", "at": "2026-11-18T00:00:00Z"}}}
        self.assertFalse(P.hit_throttle(st, "k", "2026-11-19T03:00:00Z", "off-brief"))
        st["fail"]["k"]["at"] = "2026-11-19T03:05:00Z"
        self.assertTrue(P.hit_throttle(st, "k", "2026-11-19T03:00:00Z", "no-transcript"))
        self.assertFalse(P.hit_throttle(st, "k", "2026-11-19T03:00:00Z", "published"))


class SharedVideoQueuedOnce(unittest.TestCase):
    def test_a_video_in_two_peoples_lists_is_tried_once(self):
        # 实测：America.Gov 那场同时在马斯克和黄仁勋的表里，一轮试了两次
        a = {"id": "a", "zh": "甲", "aliases": [], "videos": [{"yt": "same", "d": "2026-10-01", "ch": "X"}]}
        b = {"id": "b", "zh": "乙", "aliases": [], "videos": [{"yt": "same", "d": "2026-10-01", "ch": "X"},
                                                            {"yt": "b2", "d": "2026-09-01", "ch": "X"}]}
        q = P.pending({"people": [a, b]}, {"done": {}, "fail": {}}, set())
        self.assertEqual([v["yt"] for _, v in q], ["same", "b2"])


class RunsAreLoggedForTheHealthcheck(unittest.TestCase):
    def test_log_keeps_the_last_runs(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / "runs.json"
            for i in range(P.KEEP_RUNS + 5):
                P.record_run({"at": str(i)}, f)
            rows = json.loads(f.read_text())
            self.assertEqual(len(rows), P.KEEP_RUNS)
            self.assertEqual(rows[-1]["at"], str(P.KEEP_RUNS + 4))

    def run_check(self, runs, now="2026-11-19T12:00:00"):
        import tempfile
        import healthcheck as H
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "people.json").write_text(json.dumps({"people": [{"videos": [{"yt": "x"}]}]}))
            if runs is not None:
                (d / "people-runs.json").write_text(json.dumps(runs))
            old, H.DATA = H.DATA, d
            try:
                r = H.Report()
                H.check_people_channel(r, dt.datetime.fromisoformat(now).replace(tzinfo=dt.timezone.utc))
            finally:
                H.DATA = old
        return r

    def test_stalled_step_is_a_hard_failure(self):
        r = self.run_check([{"at": "2026-11-16T02:00:00Z", "tried": 4, "published": 1, "pending": 700}])
        self.assertTrue(r.bad, r.warn)

    def test_four_empty_rounds_warn(self):
        row = {"at": "2026-11-19T02:00:00Z", "tried": 12, "published": 0, "pending": 700,
               "results": {"off-brief": 12}}
        r = self.run_check([row] * 4)
        self.assertFalse(r.bad)
        self.assertTrue(any("一篇没发" in w for w in r.warn), r.warn)

    def test_a_healthy_round_is_green(self):
        r = self.run_check([{"at": "2026-11-19T02:00:00Z", "tried": 12, "published": 3, "pending": 700}])
        self.assertFalse(r.bad)
        self.assertFalse(r.warn)
        self.assertTrue(r.ok)

    def test_never_ran_is_a_note_not_a_failure(self):
        r = self.run_check(None)
        self.assertFalse(r.bad)
        self.assertTrue(r.warn)


class ArticlesLinkToTheirPerson(unittest.TestCase):
    def test_every_member_article_links_its_person_page(self):
        eps = [json.loads(f.read_text()) for f in (ROOT / "data" / "episodes").glob("*.json")]
        ps = P.load()["people"]
        for p, rows in zip(ps, P.members(eps, ps).values()):
            for x in rows:
                html = (ROOT / "p" / x["slug"] / "index.html").read_text()
                self.assertIn(f'href="/podcast/people/{p["id"]}/"', html, x["slug"])


class PeopleVerdictsAreNotCoreVerdicts(unittest.TestCase):
    """2026-11-19 CI 红：Lex（优质源）的夜市那集按人物尺子判了 4 分，账本 src=lex，
    两条「优质源只拦广告」的守护把它当成错拦。人物尺子判的要能被认出来——而且只认它。"""

    def setUp(self):
        import run as R
        from lib import triage
        self.R, self.t = R, triage

    def v(self, rubric):
        return {"skip": "off-brief", "src": "lex", "tier": 3, "score": 4.0, "kind": "闲聊",
                "rubric": rubric}

    def test_people_rubric_verdict_is_recognised(self):
        self.assertTrue(self.R.is_people_verdict(self.v(self.t.rubric_id({"rubric": "people"}))))

    def test_regular_verdicts_are_not_excused(self):
        self.assertFalse(self.R.is_people_verdict(self.v(self.t.rubric_id())))
        self.assertFalse(self.R.is_people_verdict(self.v("oldoldold0")))
        self.assertFalse(self.R.is_people_verdict(self.v(None)))

    def test_the_feed_side_does_not_reopen_people_verdicts(self):
        v = self.v(self.t.rubric_id({"rubric": "people"}))
        self.assertFalse(self.R._verdict_is_stale(v, {"tier": 1}, self.t.rubric_id()))


class YoutubeCoversAreRealImages(unittest.TestCase):
    """2026-11-19：乔布斯斯坦福演讲的封面是 YouTube 的 404 灰色占位图。"""

    def test_thumb_falls_back_to_a_size_that_exists(self):
        import subprocess
        import addvideo as A
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd[-1])
            code = "200" if cmd[-1].endswith("hqdefault.jpg") else "404"
            return subprocess.CompletedProcess(cmd, 0, stdout=code, stderr="")
        old, A.subprocess.run = A.subprocess.run, fake
        try:
            got = A.yt_thumb("Hd_ptbiPoXM")
        finally:
            A.subprocess.run = old
        self.assertTrue(got.endswith("/hqdefault.jpg"), got)
        self.assertTrue(seen[0].endswith("/maxresdefault.jpg"), "先试最大的那档")

    def test_cover_cache_refuses_an_http_error_body(self):
        import subprocess
        import cache_covers as C
        argv = []

        def boom(*a, **k):
            raise OSError("python 的证书库不认本机代理")

        def fake(cmd, **kw):
            argv.append(cmd)
            # curl -f 遇到 404：退出码 22、没有正文
            fail = "-f" in "".join(x for x in cmd if x.startswith("-") and not x.startswith("--"))
            return subprocess.CompletedProcess(cmd, 22 if fail else 0,
                                               stdout=b"" if fail else b"GIF89a-placeholder", stderr=b"404")
        old_u, old_r = C.urllib.request.urlopen, subprocess.run
        C.urllib.request.urlopen, subprocess.run = boom, fake
        try:
            with self.assertRaises(Exception):
                C._fetch("https://i.ytimg.com/vi/x/maxresdefault.jpg")
        finally:
            C.urllib.request.urlopen, subprocess.run = old_u, old_r
        self.assertTrue(argv, "没走到 curl 那条路")


class BackfillTakesTheRunLock(unittest.TestCase):
    """人物补跑在日更空档里连着跑，必须和 run.py 抢同一把锁——并发写 state.json 会静默丢数据。"""

    def test_no_lock_means_no_work_and_no_log(self):
        import run as R
        import addvideo as A
        calls = []
        # 全部打桩：万一锁的判断回退了，这条测试也不许真的写账本、真的上网
        old = (R.acquire_run_lock, R.process, R.save_state, P.record_run, A.meta)
        R.acquire_run_lock = lambda *a, **k: False
        R.process = lambda *a, **k: calls.append("process") or "published"
        R.save_state = lambda *a, **k: calls.append("save")
        P.record_run = lambda *a, **k: calls.append("record")
        A.meta = lambda *a, **k: {"title": "t"}
        try:
            self.assertEqual(P.run_next(1, dry=False), 0)
        finally:
            R.acquire_run_lock, R.process, R.save_state, P.record_run, A.meta = old
        self.assertEqual(calls, [], "拿不到锁还在干活／留痕")


class FewerYoutubeRequests(unittest.TestCase):
    """2026-11-19：补跑第一批 4 条就撞上 YouTube「要登录」。少发请求是唯一能加速的地方。"""

    def test_captions_for_a_video_are_fetched_once_per_process(self):
        from lib import transcript as T
        calls = []

        def fake(vid, lang):
            calls.append(vid)
            return {"segments": [{"text": "hi"}], "words": 1}
        old = (T._from_youtube, T.shutil.which)
        T._from_youtube, T.shutil.which = fake, (lambda *_: "/usr/bin/yt-dlp")
        T._YT_MEMO.clear()
        try:
            a = T.from_youtube("abcdefghijk", "en")
            a["segments"].append({"text": "调用方改了自己那份"})
            b = T.from_youtube("abcdefghijk", "en")
        finally:
            T._from_youtube, T.shutil.which = old
            T._YT_MEMO.clear()
        self.assertEqual(calls, ["abcdefghijk"], "选题取样和取稿各下了一次")
        self.assertEqual(len(b["segments"]), 1, "缓存被调用方改脏了")

    def test_a_failed_fetch_is_not_remembered(self):
        from lib import transcript as T
        calls = []
        old = (T._from_youtube, T.shutil.which)
        T._from_youtube = lambda vid, lang: calls.append(vid)   # 返回 None：可能只是限流
        T.shutil.which = lambda *_: "/usr/bin/yt-dlp"
        T._YT_MEMO.clear()
        try:
            T.from_youtube("abcdefghijk", "en")
            T.from_youtube("abcdefghijk", "en")
        finally:
            T._from_youtube, T.shutil.which = old
            T._YT_MEMO.clear()
        self.assertEqual(len(calls), 2)

    def test_lead_metadata_skips_the_watch_page(self):
        import addvideo as A
        old = A.yt_thumb
        A.yt_thumb = lambda vid: f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        try:
            m = P.lead_meta({"yt": "abcdefghijk", "t": "Title", "sec": 1800, "d": "2026-01-01"})
            none = P.lead_meta({"yt": "abcdefghijk", "d": "2026-01-01"})
        finally:
            A.yt_thumb = old
        self.assertEqual((m["title"], m["duration"]), ("Title", 1800))
        self.assertIsNone(none, "线索缺字段时应回落到 watch 页")


if __name__ == "__main__":
    unittest.main()


class ThrottledCaptionsSwitchToAudio(unittest.TestCase):
    """2026-11-20：字幕一被限流整批就停，一天一夜发 2 篇；同一时刻音频照常能下。"""

    def _run(self, cooling_until, env=None):
        import os
        import time
        import run as R
        import addvideo as A
        from lib import transcript as T
        from lib import llm
        calls, rows = [], []
        old = (R.acquire_run_lock, R.process, R.save_state, R.load_state,
               P.record_run, A.meta, P.lead_meta, T.acquire, T.cached,
               T._YT_COOL["until"], os.environ.get("PEOPLE_AUDIO_FIRST"))
        old_avail = llm.available
        # CI 上既没有 claude 也没有 key：不桩掉，run_next 在「没有模型」那一步就退了，
        # 测试量到的是一个空列表（11-25 起 CI 连红两天就是这个）。
        llm.available = lambda: True
        R.acquire_run_lock = lambda *a, **k: True
        R.process = lambda *a, **k: calls.append("process") or "off-brief"
        R.save_state = lambda *a, **k: None
        R.load_state = lambda *a, **k: {"done": {}, "fail": {}, "fp": {}}
        P.record_run = lambda row, *a, **k: rows.append(row)
        A.meta = lambda *a, **k: {"title": "t"}
        P.lead_meta = lambda *a, **k: {"title": "t", "duration": 3600}
        T.acquire = lambda ep, lang, **k: calls.append(("acquire", k.get("allow"))) or None
        T.cached = lambda ep: None
        T._YT_COOL["until"] = time.time() + cooling_until
        os.environ.pop("PEOPLE_AUDIO_FIRST", None)
        if env:
            os.environ["PEOPLE_AUDIO_FIRST"] = env
        try:
            P.run_next(1, dry=False)
            cooling_after = T.yt_cooling()
        finally:
            (R.acquire_run_lock, R.process, R.save_state, R.load_state,
             P.record_run, A.meta, P.lead_meta, T.acquire, T.cached,
             T._YT_COOL["until"], prev) = old
            os.environ.pop("PEOPLE_AUDIO_FIRST", None)
            if prev is not None:
                os.environ["PEOPLE_AUDIO_FIRST"] = prev
            llm.available = old_avail
        return calls, cooling_after

    def test_cooling_means_transcribe_audio_before_processing(self):
        calls, _ = self._run(600)
        self.assertEqual(calls[:2], [("acquire", ("asr",)), "process"],
                         "字幕限流时没有先走音频转写")

    def test_audio_first_holds_captions_for_the_whole_process(self):
        calls, cooling_after = self._run(-600, env="1")
        self.assertEqual(calls[0], ("acquire", ("asr",)))
        self.assertTrue(cooling_after, "走音频之后还会去要字幕")

    def test_no_throttle_no_audio(self):
        calls, cooling_after = self._run(-600)
        self.assertNotIn(("acquire", ("asr",)), calls, "字幕好好的也去转写，白烧机器")
        self.assertIn("process", calls)
        self.assertFalse(cooling_after)


class TriageSampleReadsTheLocalTranscript(unittest.TestCase):
    """先转写落了缓存，选题样本就从缓存读——不能再去要一次字幕。"""

    def test_cached_transcript_is_used_without_asking_youtube(self):
        from lib import triage
        from lib import transcript as T
        asked = []
        old = (T.cached, T.from_youtube)
        T.cached = lambda ep: {"segments": [{"text": "first principles " * 50}]}
        T.from_youtube = lambda *a, **k: asked.append(a) or None
        try:
            out = triage._caption_sample_uncached(
                {"youtube_id": "abcdefghijk", "guid": "abcdefghijk", "title": "t"},
                {"kind": "youtube", "lang": "en"})
        finally:
            T.cached, T.from_youtube = old
        self.assertIn("first principles", out)
        self.assertEqual(asked, [], "有本机文稿还去要字幕")


class TitleOnlyTriageMustStillAnswer(unittest.TestCase):
    """只有标题时 haiku 回「请提供字幕」而不是 JSON（11-19→20 约 51 次里 22 次）。"""

    def _brief(self, kind):
        from lib import triage
        old = triage._caption_sample
        triage._caption_sample = lambda ep, src: ""
        try:
            return triage._brief({"title": "Steve Jobs D8", "notes": "", "duration": 5000},
                                 {"name": "x", "kind": kind, "cat": "biz", "person": "乔布斯"})
        finally:
            triage._caption_sample = old

    def test_youtube_title_only_asks_for_a_score_anyway(self):
        self.assertIn("不要索要材料", self._brief("youtube"))

    def test_other_sources_are_not_told_to_score_low(self):
        # 非 YouTube 源的低分会落成永久「不做」，不能劝它往低了给
        self.assertNotIn("5 分以下", self._brief("podcast"))


class PeopleTriageSeesWholeParagraphs(unittest.TestCase):
    """12 段 × 200 字时，人物尺子的判词反复是「字幕碎片化」——在给抽样扣分（2026-11-23）。"""

    def _sample(self, src):
        from lib import triage
        from lib import transcript as T
        words = " ".join(f"w{i}" for i in range(20000))
        old = (T.cached, T.from_youtube)
        T.cached = lambda ep: {"segments": [{"text": words}]}
        T.from_youtube = lambda *a, **k: None
        try:
            return triage._caption_sample_uncached(
                {"youtube_id": "abcdefghijk", "guid": "abcdefghijk", "title": "t"}, src)
        finally:
            T.cached, T.from_youtube = old

    def test_people_rubric_gets_four_long_windows(self):
        out = self._sample({"kind": "youtube", "lang": "en", "rubric": "people"})
        parts = out.split(" …… ")
        self.assertEqual(len(parts), 4)
        self.assertGreaterEqual(min(len(x) for x in parts), 1900)

    def test_default_rubric_is_unchanged(self):
        out = self._sample({"kind": "youtube", "lang": "en"})
        self.assertEqual(len(out.split(" …… ")), 12)
        self.assertLessEqual(len(out), 2400 + 12 * 4)

    def test_rubric_change_reopens_old_people_rejections(self):
        # 尺子改了，旧尺子判掉的人物视频要重判；指纹不变就不会
        self.assertTrue(P._stale_off_brief({"skip": "off-brief", "rubric": "6404b08f74"}))


class OldPeopleRubricsAreStillPeople(unittest.TestCase):
    """改了人物尺子之后，旧尺子判的人物视频仍归人物，不能被当成「优质源被错拦」。"""

    def test_the_first_people_fingerprint_is_recognised(self):
        import run as R
        self.assertTrue(R.is_people_verdict({"skip": "off-brief", "rubric": "6404b08f74"}))

    def test_every_people_fingerprint_in_the_ledger_is_recognised(self):
        # 从产物出发：账本里 src 是 ch-* 的判决一定是人物尺子判的；它们的指纹都得认得
        import json
        import run as R
        st = json.loads((P.DATA / "state.json").read_text())
        miss = sorted({v.get("rubric") for v in st["done"].values()
                       if isinstance(v, dict) and str(v.get("src", "")).startswith("ch-")
                       and v.get("rubric") and not R.is_people_verdict(v)})
        self.assertEqual(miss, [], "人物尺子改过指纹，旧指纹没登记进 PEOPLE_RUBRICS_PAST")


class NoModelNoRun(unittest.TestCase):
    """2026-11-23：补跑的 PATH 里没有 claude，选题放行、写稿报错，十分钟给 54 条线索记了失败。"""

    def test_without_a_model_nothing_is_tried_or_recorded(self):
        import run as R
        from lib import llm
        calls = []
        old = (llm.available, R.acquire_run_lock, R.process, P.record_run)
        llm.available = lambda: False
        R.acquire_run_lock = lambda *a, **k: calls.append("lock") or True
        R.process = lambda *a, **k: calls.append("process") or "error"
        P.record_run = lambda *a, **k: calls.append("record")
        try:
            self.assertEqual(P.run_next(1, dry=False), 0)
        finally:
            llm.available, R.acquire_run_lock, R.process, P.record_run = old
        self.assertEqual(calls, [], "没有模型还在处理线索／留痕")


class BackfillStopsTakingLeadsAtTheDeadline(unittest.TestCase):
    """2026-11-27：一批能跑六个多小时，20:50 开的一批会压住 21:30 的日更。到点就不再开新的线索。"""

    def _run(self, stop_at):
        import os
        import run as R
        import addvideo as A
        from lib import transcript as T
        from lib import llm
        calls = []
        old = (llm.available, R.acquire_run_lock, R.process, R.save_state, R.load_state,
               P.record_run, A.meta, P.lead_meta, T.cached, os.environ.get("PEOPLE_STOP_AT"))
        llm.available = lambda: True
        R.acquire_run_lock = lambda *a, **k: True
        R.process = lambda *a, **k: calls.append("process") or "off-brief"
        R.save_state = lambda *a, **k: None
        R.load_state = lambda *a, **k: {"done": {}, "fail": {}, "fp": {}}
        P.record_run = lambda *a, **k: None
        A.meta = lambda *a, **k: {"title": "t"}
        P.lead_meta = lambda *a, **k: {"title": "t", "duration": 3600}
        T.cached = lambda ep: {"segments": [1]}
        os.environ["PEOPLE_STOP_AT"] = str(stop_at)
        try:
            P.run_next(1, dry=False)
        finally:
            (llm.available, R.acquire_run_lock, R.process, R.save_state, R.load_state,
             P.record_run, A.meta, P.lead_meta, T.cached, prev) = old
            os.environ.pop("PEOPLE_STOP_AT", None)
            if prev is not None:
                os.environ["PEOPLE_STOP_AT"] = prev
        return calls

    def test_past_the_deadline_no_new_lead_is_started(self):
        import time
        self.assertEqual(self._run(time.time() - 60), [], "到点了还在开新的线索")

    def test_before_the_deadline_nothing_changes(self):
        import time
        self.assertEqual(self._run(time.time() + 3600), ["process"] * 3)

    def test_no_deadline_set_nothing_changes(self):
        self.assertEqual(self._run(0), ["process"] * 3)

    def test_the_backfill_script_exports_the_deadline_from_until(self):
        import datetime as dt
        import re
        import subprocess
        sh = (ROOT / "scripts" / "backfill-people.sh").read_text()
        line = next(l for l in sh.splitlines() if l.startswith("PEOPLE_STOP_AT="))
        self.assertRegex(sh, r"\n\s*export PEOPLE_STOP_AT\n")
        self.assertLess(sh.index("PEOPLE_STOP_AT="), sh.index("pipeline/people.py --next"))
        got = subprocess.run(["bash", "-c", f'UNTIL=21:00; {line}; echo "$PEOPLE_STOP_AT"'],
                             capture_output=True, text=True).stdout.strip()
        want = dt.datetime.combine(dt.date.today(), dt.time(21, 0)).timestamp()
        self.assertEqual(int(got), int(want), "截止时间不是今天的 UNTIL")


class SameTalkFromAnotherUploaderIsNotWrittenTwice(unittest.TestCase):
    """2026-11-27：马斯克达沃斯那场发了 6 篇，CES 2026 同一批发了 2 篇。标题、日期、时长都对不上，
    只有转写对得上。这里真跑 run.process：重复的那条要在调模型之前停下。"""

    TALK = " ".join(f"word{i}" for i in range(3000))
    OTHER = " ".join(f"other{i}" for i in range(3000))

    def _process(self, text, published_text=TALK, published=True, extra_done=None):
        import contextlib, io, unittest.mock as mock
        import run as R
        person = {"id": "musk", "zh": "马斯克", "videos": [
            {"yt": "AAAAAAAAAAA", "ch": "DWS News", "d": "2026"},
            {"yt": "BBBBBBBBBBB", "ch": "Yahoo Finance", "d": "2026"}]}
        blob = {"people": [person]}
        src_a = P.channel_source("DWS News", person, P._registered())
        src_b = P.channel_source("Yahoo Finance", person, P._registered())
        key_a, key_b = R.eid(src_a["id"], "AAAAAAAAAAA"), R.eid(src_b["id"], "BBBBBBBBBBB")
        state = {"done": dict(extra_done or {}), "fail": {}, "fp": {}}
        if published:
            state["done"][key_a] = {"slug": "x", "at": "2026-11-27T00:00:00Z"}
        cache = {"AAAAAAAAAAA": {"segments": [{"text": published_text}]}}
        ep = {"_src": src_b, "_key": key_b, "title": "Jensen at CES", "duration": 6641,
              "published": dt.datetime(2026, 1, 1, 12, tzinfo=dt.timezone.utc),
              "guid": "BBBBBBBBBBB", "youtube_id": "BBBBBBBBBBB", "link": "", "audio": "", "notes": ""}
        mine = {"segments": [{"text": text}], "words": 3000, "lang": "en", "kind": "asr"}

        def reached_the_model(*a, **k):
            raise AssertionError("走到写稿了")
        P._SHINGLES.clear()
        with mock.patch.object(R.T, "acquire", lambda *a, **k: mine), \
                mock.patch.object(R.T, "cached", lambda ep: cache.get(ep.get("guid"))), \
                mock.patch.object(R.T, "chapters", reached_the_model), \
                mock.patch.object(P, "load", lambda *a, **k: blob), \
                mock.patch.dict(R._triage, {"on": False}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                got = R.process(ep, state, dry=False)
            except AssertionError as ex:
                got = str(ex)
        return got, state, key_a, key_b

    def test_the_same_talk_stops_before_the_model_with_its_reason(self):
        got, st, key_a, key_b = self._process(self.TALK)
        self.assertEqual("duplicate", got)
        rec = st["done"][key_b]
        self.assertEqual(("duplicate", key_a, "transcript"), (rec["skip"], rec["of"], rec["how"]))
        self.assertGreaterEqual(rec["overlap"], 0.99)
        self.assertTrue(rec.get("pub"), "没带 pub")
        self.assertEqual({}, st["fp"], "指纹没还回去")

    def test_a_longer_upload_with_a_preshow_is_still_the_same_talk(self):
        # CES 那两条：一条带 17 分钟开场。重合量按较短那份算
        got, *_ = self._process(" ".join(f"pre{i}" for i in range(600)) + " " + self.TALK)
        self.assertEqual("duplicate", got)

    def test_a_different_talk_goes_on_to_be_written(self):
        got, st, _, key_b = self._process(self.OTHER)
        self.assertEqual("走到写稿了", got)
        self.assertNotIn(key_b, st["done"])

    def test_only_published_ones_count(self):
        # 被选题拦下的那条（没有 slug）不是「已经写过」
        got, *_ = self._process(self.TALK, published=False)
        self.assertEqual("走到写稿了", got)

    def test_tiny_transcripts_are_not_compared(self):
        # 两份几乎空的转写「完全重合」不说明任何事
        got, *_ = self._process("a b c d e f g h", published_text="a b c d e f g h")
        self.assertEqual("走到写稿了", got)

    def test_the_threshold_sits_in_the_measured_gap(self):
        # 实测：重复的 ≥0.47，不同的场 ≤0.07
        self.assertTrue(0.07 < P.TWIN_OVERLAP < 0.47)


class TriageOnlyTranscribesTheSampleFirst(unittest.TestCase):
    """2026-11-27：每条先整段转写再选题，一条 15–20 分钟，而选题拦下约 5/6。
    改成只转写选题要看的 4 段（实测 4 条：样本分和全文分一模一样），过了再转全文。"""

    def _sample(self, texts_by_start, dur=3000):
        import pathlib, types, unittest.mock as mock
        from lib import transcript as T
        starts = []

        def run(cmd, **kw):
            starts.append(int(cmd[cmd.index("-ss") + 1]))
            pathlib.Path(cmd[-1]).write_bytes(b"x")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        def asr(path, lang):
            return [{"t": 0, "text": texts_by_start(starts[-1])}]
        with mock.patch.object(T, "_yt_audio", lambda vid, td, want_dur=0: pathlib.Path(td) / "yt.m4a"), \
                mock.patch.object(T, "_ffmpeg", lambda: "/usr/bin/ffmpeg"), \
                mock.patch.object(T, "local_available", lambda: True), \
                mock.patch.object(T.subprocess, "run", run), \
                mock.patch.object(T, "_local_asr", asr):
            out = T.asr_sample({"youtube_id": "AAAAAAAAAAA", "duration": dur}, "en", (0.05, 0.275, 0.5, 0.725))
        return out, starts

    def test_four_windows_at_the_same_places_the_triage_samples(self):
        out, starts = self._sample(lambda s: f"talk{s} " * 300)
        self.assertEqual(starts, [150, 825, 1500, 2175])
        self.assertEqual(out.count(" …… "), 3)
        self.assertTrue(all(len(p) <= 2000 for p in out.split(" …… ")))

    def test_a_window_on_silence_moves_later(self):
        # 直播转载的暖场：Whisper 对着静音只会编「Thank you.」
        out, starts = self._sample(lambda s: "Thank you. " if s < 300 else f"talk{s} " * 300)
        self.assertEqual(starts[:3], [150, 300, 825], "落在静音上没有往后挪")
        self.assertNotIn("Thank you", out)

    def test_mostly_silent_means_no_sample(self):
        out, _ = self._sample(lambda s: "Thank you. " if s < 1400 else f"talk{s} " * 300)
        self.assertEqual(out, "", "一半以上没话还拿去判，样本就是垃圾")

    def test_no_duration_no_sample(self):
        out, starts = self._sample(lambda s: "x " * 999, dur=0)
        self.assertEqual((out, starts), ("", []))

    def _people_round(self, sample, twin=None, state=None):
        import os, unittest.mock as mock
        import run as R
        import addvideo as A
        from lib import transcript as T, triage, llm
        calls = []
        os.environ["PEOPLE_AUDIO_FIRST"] = "1"
        try:
            with mock.patch.object(llm, "available", lambda: True), \
                    mock.patch.object(R, "acquire_run_lock", lambda *a, **k: True), \
                    mock.patch.object(R, "process", lambda ep, *a, **k: calls.append(("process", ep.get("_asr_ok"))) or "off-brief"), \
                    mock.patch.object(R, "save_state", lambda *a, **k: None), \
                    mock.patch.object(R, "load_state", lambda *a, **k: state if state is not None else {"done": {}, "fail": {}, "fp": {}}), \
                    mock.patch.object(P, "twin", lambda *a, **k: twin), \
                    mock.patch.object(P, "record_run", lambda *a, **k: None), \
                    mock.patch.object(A, "meta", lambda *a, **k: {"title": "t"}), \
                    mock.patch.object(P, "lead_meta", lambda *a, **k: {"title": "t", "duration": 3600}), \
                    mock.patch.object(T, "cached", lambda ep: None), \
                    mock.patch.object(T, "asr_sample", lambda *a, **k: sample), \
                    mock.patch.object(T, "acquire", lambda *a, **k: calls.append("full")), \
                    mock.patch.object(triage, "prime_sample", lambda ep, s: calls.append(("primed", len(s)))):
                P.run_next(1, dry=False)
        finally:
            os.environ.pop("PEOPLE_AUDIO_FIRST", None)
            T._YT_COOL["until"] = 0
        return calls

    def test_with_a_sample_no_full_transcription_before_triage(self):
        calls = self._people_round("x" * 5000)
        self.assertEqual(calls[:2], [("primed", 5000), ("process", True)])
        self.assertNotIn("full", calls, "样本有了还先整段转写")

    def test_a_duplicate_is_caught_on_the_sample(self):
        """同一场的另一份上传，样本就认得出：不选题、不转全文、不写稿（11-30 一条 GTC 白转 26 分钟）。"""
        st = {"done": {}, "fail": {}, "fp": {}}
        calls = self._people_round("x" * 5000, twin=("ch-kept-0000000000", 0.81), state=st)
        self.assertEqual(calls, [], "认出重复了还往下走")
        self.assertTrue(st["done"], "认出的重复没进账本，下一轮还会再下载、再转写")
        for row in st["done"].values():
            self.assertEqual((row["skip"], row["of"], row["how"]), ("duplicate", "ch-kept-0000000000", "sample"))

    def test_without_a_sample_it_falls_back_to_the_full_transcript(self):
        calls = self._people_round("")
        self.assertEqual(calls[:2], ["full", ("process", True)])

    def test_after_triage_passes_the_full_transcript_is_not_deferred(self):
        """选题过了、字幕还在冷却：run.process 取全文时不能「留给下一轮」。"""
        src = (ROOT / "pipeline" / "run.py").read_text()
        i = src.index("tr = T.acquire(ep, s.get(\"lang\", \"en\")")
        self.assertIn('ep.get("_asr_ok")', src[i:i + 500])
