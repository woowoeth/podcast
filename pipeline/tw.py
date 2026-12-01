#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""繁体版：把构建好的简体站整树转到 /podcast/tw/。

由 build.py 在最后调用 —— 必须由 build.py 自己产出，不能是另一个脚本，
因为 CI 有两条判据是「跑一遍 build.py 后 git diff 必须干净」和「连续两次构建
结果一致」。繁体站如果由别的脚本生成，这两条就管不到它，内容一改它就悄悄过期。

三条和主站同样的规矩：

① **URL 一个字都不能动。** 这个站比主站更要紧 —— 256 个节目页的目录名
   本身就是中文（`p/2026-08-30-asianometry-别只盯着光刻机…`）。转换前先把
   所有 href/src 以及任何以 http、/、#、% 开头的属性值挖出来占位，转完再放回。

② **占位符不能用 \\x00。** OpenCC 底层是 C 字符串，遇 \\x00 直接截断，
   转出来的页面里 URL 会被正文填满，而页面照样渲染。用私用区字符。

③ **只对简体源转一次。** 不对 tw/ 再转。

用 s2tw 不用 s2twp：后者会替换词汇（信息→資訊、对象→物件、支持→支援），
这个站的正文是播客摘要，混着技术词和日常叙述，词汇替换误伤面比收益大。
"""
import json as _json
import os
import re
import shutil

import opencc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "tw")
ALLOW = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tw_allow.txt")
# 日更的模型审阅记录（pipeline/twreview.py 写）：ok 和 tw_allow.txt 一样算「审过、是对的」，
# fix 是模型判错、改法合规的三字片段，convert 最后一并套用。放 data/ 不放 pipeline/：
# 日更只提交 data/ 和建站产物，开头还会把 pipeline/ 改回 HEAD。
REVIEW = os.path.join(ROOT, "data", "tw-review.json")
_REVIEW = None


def _review():
    global _REVIEW
    if _REVIEW is None:
        try:
            with open(REVIEW, encoding="utf-8") as fh:
                _REVIEW = _json.load(fh)
        except (OSError, ValueError):
            _REVIEW = {}
    return _REVIEW


def reset_review():
    global _REVIEW
    _REVIEW = None

_cc = opencc.OpenCC("s2tw")

# 一简多繁里两边都讲得通、必须逐处确认的字
AMBIGUOUS = "髮隻餘覆複麵乾鬆檯曆製彆繫捲穀僕醜範衝徵"

# ── 修正表：OpenCC 转错、逐条在真实语料里核对过 ──────────────────
FIX = [
    # 2026-10-15 审新稿：「不断发债」「中美发展」的发被切成头发的髮；「冲调」（粉加水）是沖不是衝。
    # 「髮債」「衝調」两种组合在任何语境里都不对，可以写宽；「美髮展」可能是「美髮展覽」，写窄。
    ("髮債", "發債"), ("衝調", "沖調"), ("中美髮展", "中美發展"),
    # 2026-12-01：「中国不断发布……」被切成「不斷髮布」（断发＝剪头发）。写窄：「理髮布」是理发用的围布
    ("斷髮布", "斷發布"),
    # 「白干两年」是白做了两年，干＝做；「白乾」本身是一种酒，写窄
    ("白乾兩", "白幹兩"),
    # 2026-10-09 审新稿：「只」作「仅仅」被转成量词「隻」；「不系统」被切成「不繫」
    # 写窄：「這隻佔據山頭的狼」「這隻覆蓋著羽毛的鳥」的隻是对的量词
    ("這隻佔工", "這只佔工"), ("一半隻貢獻", "一半只貢獻"), ("這隻覆蓋了", "這只覆蓋了"),
    ("病隻影響", "病只影響"), ("不繫統", "不系統"),
    # 白名单里登记成「看过、没错」的 7 处老错（审查查出）
    ("媒體隻影", "媒體只影"), ("這隻需要", "這只需要"), ("那隻用管", "那只用管"),
    ("那隻會變", "那只會變"), ("到大隻做", "到大只做"), ("最多隻受", "最多只受"),
    ("最多隻碰", "最多只碰"),
    # 2026-10-10：「这么在干的」的干是「做」；「那只会这个」的只是「仅仅」（写窄：「放在乾的地方」「那隻會說話的鸚鵡」是对的）
    ("這麼在乾", "這麼在幹"), ("那隻會這個", "那只會這個"),
    # 2026-10-10 罗永浩全集：只作「仅仅」；「基金发行」被切成「金发」；姓氏「范」不转「範」（携程范敏）
    ("大多隻聽", "大多只聽"), ("千六隻為", "千六只為"), ("基金髮行", "基金發行"),
    ("南鵬、範敏", "南鵬、范敏"), ("IT,範敏", "IT,范敏"), ("IT，範敏", "IT，范敏"),
    # 人名「周润发」；「干死 GoPro」的干是动词（写窄：「植物乾死」是对的）
    ("周潤髮", "周潤發"), ("乾死GoPro", "幹死GoPro"),
    # 液面（液体表面）不是面条；写窄 —— 「蛋液麵包」「麵糊」是对的
    ("液麵頂", "液面頂"), ("液麵被", "液面被"), ("液麵光", "液面光"), ("液麵、", "液面、"),
    # 被海浪冲上岸是「沖」（水冲），不是「衝」（冲撞）。写窄：「衝上來」本身多数是对的
    ("海岸上衝上來", "海岸上沖上來"),
    # 副词「只」被当成量词「隻」。量词的用法（一隻手/每隻眼/船隻/艦隻）不动。
    ("是隻", "是只"), ("別隻", "別只"), ("多隻有", "多只有"), ("多隻能", "多只能"),
    ("艦隻能", "艦只能"), ("艦隻有", "艦只有"), ("萬隻是", "萬只是"),
    ("億隻是", "億只是"), ("萬隻剩", "萬只剩"), ("那隻會把", "那只會把"),
    ("多隻要", "多只要"), ("是隻要", "是只要"), ("隻要有", "只要有"),
    # 「最多只是描述回报」。写窄不写宽：「多隻是」会误伤「一百多隻是母的」
    # 这种真量词用法，而站上正有 ologies、naturepod 这类自然节目。
    ("最多隻是", "最多只是"), ("多半隻是", "多半只是"),
    # 「四年半只融了几百万」——「年半」是时间，后面的「只」是副词。
    # 「年半隻雞」不成话，所以这条不会误伤量词。
    ("年半隻", "年半只"),
    # 2026-11-18：「鸡只是觉得那是玉米泡芙」被切成「雞隻／是」。写窄：台湾用语里「雞隻」本身是名词
    # （「雞隻是禽流感的宿主」是对的），只修「只是觉得」这一种副词用法。
    ("雞隻是覺得", "雞只是覺得"),
    # 今天第四批同形状的：副词「只」被切成量词。
    # **不写通则**：这个歧义是真的 ——「一隻有毒的蜘蛛」里的隻＋有就是量词，
    # 一条「隻＋动词→只」的通则会把它误伤。只能一条条按语料收。
    # 「发现」被转成头发的髮。**不能写宽的「髮現→發現」**：
    # 「白髮現象」「長髮現身」里的 髮 是头发，現 属于后面的词。
    ("推斷髮現", "推斷發現"), ("擅長髮現", "擅長發現"),
    # 「码头直发的新鲜鱼」——直接发货，不是直发型。
    ("碼頭直髮", "碼頭直發"),
    # 「复兴」被转成「覆」。覆是覆盖/倾覆，「覆興」不成词，可以写宽。
    ("覆興", "復興"),
    ("破百隻是", "破百只是"),   # 「油价破百只是开始」
    # OpenCC 把「上复」整词当成书信用语「上覆」（＝在此回覆），于是
    # 「从这个根因上复合、生长出来」变成「上覆合」。错在词边界，不在「复合」
    # 本身（单独转「复合」→「複合」是对的），所以只钉这一个前缀。
    ("上覆合", "上複合"),
    ("上覆雜", "上複雜"),   # 「进化上复杂」—— 同样是「上复」被当成书信用语
    # 「爱迪生发明」：「生发」被当成 生髮（长头发），于是变成「愛迪生髮明」。
    ("生髮明", "生發明"),
    ("生髮工", "生發工"),   # 「大学生发工资」——「生发」又一次被当成长头发
    ("養髮展", "養發展"),   # 「培养发展体系」——「养发」同一族
    ("頭髮言", "頭發言"),   # 「开头发言」——「头发」同一族
    ("多隻是", "多只是"),   # 「至多只是」——「只」是副词
    # 「月之暗面」是公司名，「面」不是面条；「面团」被当成整词转成了 麵糰。
    ("暗麵糰", "暗面團"),
    # 「干的是…」「干的所有的活」：干＝做，不是乾。只钉这两个无歧义的组合，
    # 不动泛用的「乾的」——那个真有「干燥的那个」的意思。
    ("乾的是", "幹的是"), ("乾的所有", "幹的所有"),
    # 「乾的活」不分前后文：活是活计，前面的干只能是「做」。原来只钉了「，乾的活」「乾的活還」两种，
    # 全站还漏着 9 处（「CPU要乾的活」「P 系列乾的活」「VP 該乾的活」……，2026-10-14）。
    ("乾的活", "幹的活"),
    ("二隻是", "二只是"),   # 「第一第二只是一句口号」——副词
    ("多隻訓", "多只訓"), ("多隻做", "多只做"), ("多隻能", "多只能"),
    # 「大多只训过 7B」——「大多只」里的只是副词，不是量词

    # **姓氏。** OpenCC 不知道这是人名，照词义把 余→餘、范→範、发→髮。
    # 实测三个人名被改姓：地平线余凯（19 处）、范卫锋（16）、《前浪》导演范世广（11）。
    ("餘凱", "余凱"), ("範衛鋒", "范衛鋒"), ("範世廣", "范世廣"),
    # 「同样的内容不同人发量不一样」—— 这是分发量，不是头发
    ("人髮量", "人發量"),
    # 2026-09-24 审 125 条新增上下文挑出的 5 处：
    ("乾重活", "幹重活"),        # 营养不良、干重活——出力，不是干燥
    ("乾的事", "幹的事"),        # 客户用 agent 干的事
    ("製衡", "制衡"),            # 四重制衡——牵制，不是制造
    ("家產製", "家產制"),        # patrimonialism，一种制度
    ("髮針頭", "發針頭"),        # 派发针头的人，不是头发
    # 又一个词边界错：OpenCC 把「单只」整词当成「單隻」（一只），于是
    # 「官方表格和账单只有英法两种语言」变成「賬單隻有」。同一个坑还有
    # 菜单/名单/清单/订单 + 只有。钉在「單隻有」这个组合上：
    # 真要说「单只有损坏」，中文更常写成「只有一隻」，不走这个词序。
    ("單隻有", "單只有"),
    # 又一个词边界错：OpenCC 认得「卷开」（卷开一张纸）这个词，于是
    # 「本卷开头」变成「本捲開頭」。「本卷」单独转是对的（本卷／上卷／
    # 第三卷都不动），错只出在后面跟着「开」。钉这个组合：
    # 「本卷」指这一卷书，不可能是「把本子卷开」。
    ("本捲開", "本卷開"),
    # 「系到」是个词（联系到），于是「从五系到七系」变成「五繫到七系」。
    # 这里的「系」是产品代系（五系／七系），不是联系。钉在数字后面那个位置。
    ("五繫到", "五系到"),
    ("三繫到", "三系到"),
    ("七繫到", "七系到"),
    # 「制表」是个词（制表格），于是「三进制表示」变成「三進製表示」。
    # 这里的「进制」是数制（二进制、三进制），不是制表。
    ("進製表示", "進制表示"),
    # 「有只」会被当成量词（有只猫），于是「也有只管提升能力的团队」
    # 变成「也有隻管」。这里的「只管」是副词。
    ("有隻管", "有只管"),
    # 同一族的第三例：「这只有」「那只有」里的「只」是副词，不是量词。
    ("這隻有", "這只有"),
    ("那隻有", "那只有"),
    # 「几十亿只剩几百万」：只剩＝仅剩，副词。
    ("億隻剩", "億只剩"), ("萬隻剩", "萬只剩"), ("元隻剩", "元只剩"),
    ("轉隻影響", "轉只影響"),   # 「空转只影响性价比」
    ("一半隻是", "一半只是"),   # 「这里面有一半只是扎克伯格撒谎」
    ("說這隻有", "說這只有"),   # 「Paul 说这只有假说没有数据」
    # 不写成宽的「這隻有」：「这只有毒的蜘蛛」里的隻＋有就是量词，
    # 而站上有 ologies、naturepod 这类自然节目。
    ("哪隻有", "哪只有"),     # 「知道坏人在哪，只有四小时窗口」
    # 2026-09-24 新集里的三处副词「只」。都钉在后一个字上，不写宽：
    # 「多少隻是母的」「五十多隻剩下的鸭子」里的隻是量词。
    ("也隻影", "也只影"),             # 「失败了也只影响自己」
    ("多隻剩他", "多只剩他"),         # 「到 50 多只剩他一个」
    ("有多少隻是因為", "有多少只是因為"),  # 「有多少只是因为它让我们能应对」
    # 2026-09-29：「这只解决了最平凡的部分」（theoriesofever）。钉在动词「解決」上：
    # 量词后面跟的是名词，「這隻解決」不会是「这一只」。
    ("這隻解決", "這只解決"),
    # 冲洗照片、冲洗胶卷在台湾写「沖洗」；「衝洗」不成词，不会误伤。
    ("衝洗", "沖洗"),
    # 2026-09-25：「势头发展」被切成「头发」；「一出现」被当成量词「一出（戏）」。
    ("勢頭髮展", "勢頭發展"),
    ("一齣現", "一出現"),
    ("級聯繫統", "級聯系統"),   # 「级联系统」被切成「联系」+「统」
    ("曆練", "歷練"),           # 「多年历练」被切成「年历」+「练」；「曆練」不成词，不会误伤
    ("有隻做", "有只做"),     # 「没有只做管理的人」
    ("般隻影", "般只影"),     # 「一般只影响新机型」
    # 「谷歌」是牌子名，繁体照写谷歌；穀 是谷物。NEVER 表里早就列着「穀歌」，
    # 但只列不修 —— 测试会红，产物却没人改。加上真正的修正。
    ("穀歌", "谷歌"),
    # 「范德比尔特」「范德华」里的范是音译姓氏，不是范围的範。
    # 写窄不写宽：不动泛用的「範德」，否则「規範德國的做法」会被误伤。
    ("範德比", "范德比"), ("範德華", "范德華"), ("範德堡", "范德堡"),
    # 「加拿大只有一所学校」。国名／地名后面跟「只有」是副词，不是量词。
    ("大隻有", "大只有"), ("國隻有", "國只有"), ("裡隻有", "裡只有"),
    ("中隻有", "中只有"), ("上隻有", "上只有"),
    # 「没有只靠…」= 不是仅仅依靠，副词。OpenCC 切成了量词 隻。
    ("有隻靠", "有只靠"), ("是隻靠", "是只靠"), ("隻靠", "只靠"),
    # 「被发两遍」→「被髮兩遍」。被动的「被发」永远是发送的发。
    # 唯一的反例是古语「被髮左衽」「被髮纓冠」（披散着头发）——
    # 这站发的是当代播客深读，那两个词从没出现过，
    # 真出现了就是这条规则改错它。这笔账记在这里，不藏。
    ("被髮", "被發"),
    # 「发」被当成「髮」（头发）。理髮/頭髮/美髮/假髮/毫髮/長髮 不动。
    ("人髮指", "人發指"),      # 令人发指
    ("被髮明", "被發明"), ("被髮配", "被發配"),
    # 「发射」。髮 后面永远不会跟 射 —— 整词替换比逐个前缀安全。
    ("髮射", "發射"),
    # 「指数增长发生在…」。長髮／頭髮 那个 髮 后面不会跟 生。
    ("增長髮生", "增長發生"), ("長髮生在", "長發生在"),
    # 髮 后面永远不会跟 生。这类前缀补一次不如整条收掉 ——
    # 唯一的例外是「理髮生意」这种，罕见且不在这个站的语料里。
    ("髮生", "發生"),
    # 「历史」。歷 是经历，曆 是日曆／曆法 —— 曆史 从来不对。
    # OpenCC 在「聊天历史」这种词上切成了 曆（一简多繁：历→歷/曆）。
    ("曆史", "歷史"),
    ("斷髮新", "斷發新"), ("換髮新", "換發新"),   # 不断发新券 / 换发新券
    ("秋髮起", "秋發起"),
    # 「用水冲」是冲洗，繁体作 沖；衝 是碰撞、冲突。OpenCC 认得「沖洗」
    # （在它词典里），认不得「冲多久」「冲一下」这种，于是切成了 衝。
    # 同一页里「常規沖洗」是对的、「拿水衝多久」是错的 —— 差别只在词典收没收。
    ("水衝", "水沖"), ("衝多久", "沖多久"), ("衝一下", "沖一下"),
    ("衝乾淨", "沖乾淨"), ("衝掉", "沖掉"), ("衝走", "沖走"),
    # 「发卡行」是发行银行卡，不是头发的卡子（那个在台湾叫髮夾）。
    # 这个站聊支付，「发卡」出现得很密，整词替换比逐个前缀安全。
    ("髮卡", "發卡"),
    # 「这台笔记本」的量词是臺，不是柜台的檯。
    ("檯筆記本", "臺筆記本"),
    # 「历史」被切成「历|史」
    ("年曆史", "年歷史"), ("國曆史", "國歷史"), ("長曆史", "長歷史"),
    # 「历程」同理：曆是历法（日曆、農曆），歷是经历（歷程、歷史）。
    # 「七年历程」被切成「七年历|程」，前半当成了「年历」。
    ("年曆程", "年歷程"), ("的曆程", "的歷程"), ("段曆程", "段歷程"),
    ("曆程，", "歷程，"), ("曆程。", "歷程。"), ("曆程中", "歷程中"),
    # 「面」不是「麵」。意大利麵 / 麵包 / 麵條化 是对的，不动。
    ("洋麵上", "洋面上"), ("麵部", "面部"),
    # 跨词边界切错的两处，靠 NEVER 表扫出来的：
    ("心繫統", "心系統"),    # 核心|系统 被切成 核|心系|统
    ("調製度", "調制度"),    # 强调|制度 被切成 强|调制|度
    # 「这只能证明…」的「只」是副词，不是量词。切成「这|只能」时对，
    # 切成「这只|能」就把它当成了「一隻」。NEVER 表里有「隻能」，
    # 所以这一处是被扫出来的，不是逐字审看见的。
    ("這隻能", "這只能"), ("就隻能", "就只能"), ("也隻能", "也只能"),
    # 「美国制度」被切成「美国制|度」，前半当成了「制作」。
    # NEVER 表里有「製度」，所以是被扫出来的。
    ("國製度", "國制度"), ("美製度", "美制度"), ("的製度", "的制度"),
    # 「洋流把她和母亲越冲越远」：被水推走是 沖，同「水沖」「沖走」那几条。
    # 钉在这一处：「越衝越遠」本身也可以是人往前冲。
    ("母親越衝越遠", "母親越沖越遠"),
    # **「回归」。** OpenCC 一律转成 迴歸，而台湾「返回、回到」写 回歸，
    # 迴歸 只留给统计／机器学习的 regression（自迴歸、嶺迴歸、線性迴歸、迴歸模型）
    # 和软件的回归测试（「確認沒有迴歸」）。**不写通则**：两种意思在站上一样多
    # （2026-09-28 审过 86 处上下文），「迴歸→回歸」再逐个改回统计词的写法，
    # 下一个没想到的统计词（邏輯迴歸、迴歸係數）就会被改错。
    # 均值迴歸／迴歸均值 不动：统计的「趋中回归」和金融的均值回复两边都有人这么写。
    # 能接统计词的几条钉到后一个字：「可視為迴歸問題」「後來迴歸分析」「中國的迴歸模型」
    # 「迴歸歷史數據」里的 迴歸 是 regression。
    ("迴歸前香港", "回歸前香港"), ("迴歸後香港", "回歸後香港"),   # 香港回归
    ("迴歸後英文", "回歸後英文"), ("迴歸之初", "回歸之初"),
    ("中國的迴歸是", "中國的回歸是"), ("迴歸歷史常態", "回歸歷史常態"), ("迴歸常態", "回歸常態"),
    ("被趕出到迴歸", "被趕出到回歸"), ("迴歸蘋果", "回歸蘋果"),   # 乔布斯回归苹果
    ("論戰迴歸", "論戰回歸"), ("迴歸社會", "回歸社會"), ("迴歸傳統", "回歸傳統"),
    ("迴歸舊制", "回歸舊制"), ("迴歸手工", "回歸手工"), ("迴歸產品", "回歸產品"),
    ("迴歸到實際", "回歸到實際"), ("主張迴歸", "主張回歸"), ("敘事迴歸", "敘事回歸"),
    ("權力迴歸", "權力回歸"), ("迴歸之路", "回歸之路"), ("被迫迴歸", "被迫回歸"),
    ("又一次迴歸", "又一次回歸"), ("可視為迴歸。", "可視為回歸。"), ("迴歸謝欣", "回歸謝欣"),
    ("後來迴歸：", "後來回歸："), ("為何可能迴歸", "為何可能回歸"), ("Luca 迴歸", "Luca 回歸"),
    # 2026-10-29 NEVER 表扫出的两处「发现」切错。仍不写宽的「髮現」（白髮現象）。
    ("總髮現", "總發現"),         # 「张总发现」：总|发现，不是「總髮」
    ("虛假髮現", "虛假發現"),     # 「制造虚假发现的陷阱」
    # 「以为船只是暂时停住」：上文是一艘 Karluk 号，船|只是，不是船只。
    # 写窄：「這些船隻是…」的船隻是对的。
    ("船隻是暫時", "船只是暫時"),
    ("髮函", "發函"),             # 「儿科医生发函」—— 髮 后面不会跟 函
    # 「干」作「做」被转成 乾。同 ("乾的活", "幹的活") 那一族，按语料逐条收；
    # 其中五条是早先误登记进 tw_allow.txt 的（「人類乾的」「最不應該乾的」…）。
    ("Claude乾的", "Claude幹的"), ("自己乾的這", "自己幹的這"),
    ("人類乾的", "人類幹的"), ("「環境乾的」", "「環境幹的」"),
    ("最不應該乾的", "最不應該幹的"), ("成立後乾的", "成立後幹的"),
    ("老大哥乾的", "老大哥幹的"), ("claim 的方法乾的", "claim 的方法幹的"),
    ("你乾的不夠", "你幹的不夠"),
    # 2026-11-03 审积压的 184 条新增上下文（CI 从 10-15 起红着，这一条没人审）挑出的 7 处：
    ("麵板", "面板"),             # 「TCL 并购失败和面板豪赌」—— NEVER 表里本来就有 麵板，写宽
    ("淨髮行", "淨發行"),         # 「股票的净发行量」，同「基金髮行」；不写宽，「理髮行業」是对的
    ("持有隻是", "持有只是"),     # 「长期持有只是表象」
    ("有隻讀", "有只讀"),         # 「对所有系统有只读访问权限」—— read-only
    ("但這隻佔", "但這只佔"),     # 「但这只占很小一部分」；写窄，「這隻佔據山頭的狼」是量词
    ("那隻說明", "那只說明"),     # 「那只说明你是人」
    ("覆刻", "復刻"),             # 「说明复刻这类能力门槛不高」—— 照原样再做一遍是 復刻
    # 2026-11-23 NEVER 表扫出：「黄金发现让德兰士瓦从边陲变……」被切成 黃金髮|現。
    # 写窄到「金髮現」：「金髮」本身（金色头发）是对的，「金髮現象」这种组合也几乎不会有。
    ("金髮現", "金發現"),
]

# 繁体里**绝不该出现**的组合。它们全都只可能来自分词切错 ——
# 这一条是系统性的：逐字审只能看见你想到要看的字，这张表能把
# 「核心系统→核心繫統」「强调制度→強調製度」这种一次扫出来。
# 只放高置信度的：像「隻看」「隻用」这种量词后面跟动词的情况是合法的
# （「一隻用統計學思考的火雞」），放进来会变成噪音。
# NEVER 里有几条会误伤成语。判据要能写例外，否则只能把整条规则删掉 ——
# 而删掉就把「發動機→髮動機」这类真错也放过了。
# 「牽一髮動全身」的 髮 就是头发，正确。
# 「植髮行業」「理髮行業」是植发／理发 + 行业，用字是对的（2026-10-10 罗永浩那集的「植髮行業黑話」）。
# 「七隻股票裡不到三隻能跑贏國債」：三隻（股票）+ 能，量词用对了（2026-10-29 审）。
# 不放宽成「三隻能」：「第三只能…」里的只是副词。
# 「象徵戰功獎賞的錢幣」：象徵 + 戰功，用字是对的（2026-11-19 凯撒那集；CI 从 11-20 上午红到修好）。
# 「征战」本身在繁体里是 征戰，所以 徵戰 照旧拦，只放过前面是「象」的。
NEVER_OK = ("一髮動", "千鈞一髮", "間不容髮", "植髮行", "理髮行", "三隻能跑贏", "象徵戰")

NEVER = (
    "繫統 髮生 髮明 髮現 髮展 髮布 髮起 髮動 髮配 髮送 髮表 髮言 髮揮 髮達 髮電 髮射 髮行 "
    "隻能 隻有 隻是 隻要 隻好 隻剩 "
    "麵對 麵臨 麵子 麵前 麵積 麵板 麵貌 麵向 麵試 "
    "乾部 乾預 乾擾 乾涉 曆史 曆程 曆來 徵服 徵途 徵戰 "
    "製度 體製 機製 控製 專製 限製 抑製 強製 調製度 "
    "鬆樹 穀歌 試捲 問捲 僕後 檯風 覆雜 覆習 姓範 彆的 彆人 醜時"
).split()

# 用字风格：台湾教育部把「佈」并入「布」
# 「和面向高功率…」被切成了「和麵」（揉面）+「向」。麵向 从来不对。
POST = [("佈", "布"), ("麵向", "面向"),
        # 公司自己的写法是「台積電」（台灣積體電路製造），OpenCC 一律转成「臺」
        ("臺積電", "台積電"),
        # 制度／面积／发表：這三個組合從來不對。
        # OpenCC 在「考试制度」「平方毫米面积」「被发表」上都切错了。
        ("製度", "制度"), ("麵積", "面積"), ("髮表", "發表"),
        # 「历程」从来不写成「曆程」（和 NEVER 表一致）
        ("曆程", "歷程"),
        # 制定宪法是「制」，「製」是制造：「美國製憲」
        ("製憲", "制憲")]

# 字体不在这里换了。这条替换（Noto Serif SC → TC）写于还在引 Google Fonts
# 的时候，现在产物里 **0 次命中** —— 站点改用系统 CJK 字体之后它就成了死代码。
# 繁体的字体栈现在写在 assets/site.css 的 html[lang="zh-Hant"] 里，
# 三棵树共用同一份 CSS，不需要谁去替换谁。
FONT = []

# 语言标记：繁体页必须自报繁体，否则搜索引擎和分享卡片都按简体归类。
# 这几处转换转不到（它们是标记不是正文），只能显式替换。
LOCALE = [
    # 默认分享卡：简体那张写着「原声」，繁体树用写着「原聲」的那张（gen_og_default.py）
    ("/assets/og-default.jpg", "/assets/og-default-tw.jpg"),
    ('property="og:locale" content="zh_CN"', 'property="og:locale" content="zh_TW"'),
    ('"inLanguage": "zh-CN"', '"inLanguage": "zh-TW"'),
    ('"inLanguage":"zh-CN"', '"inLanguage":"zh-TW"'),
    ("<language>zh-cn</language>", "<language>zh-tw</language>"),
    ("<language>zh-CN</language>", "<language>zh-TW</language>"),
]

URLISH = re.compile(r"^(https?:|//|/|#|\.\.?/|mailto:|data:)")
_PCT = re.compile(r"%[0-9A-Fa-f]{2}")


def _urlish(val):
    """这个属性值是地址（不转字形、要改指向），还是给人读的文字（要转字形）？

    原来的判据是「以地址开头，**或者含 %**」。含 % 那一条是给跳转页的
    `content="0;url=/podcast/p/%E5…"` 开的，但它把「增长 45%」这种描述也当成了
    地址：72 个繁体短链页、79 个繁体正文页的 og:description 一直是简体 ——
    那正是繁体读者分享出去的链接卡上的字。现在要求是真的百分号编码，
    而且不含汉字（地址里的汉字都已编码，含汉字就是给人读的）。"""
    return bool(URLISH.match(val) or (_PCT.search(val) and not _HAN_RUN.search(val)))
ATTR = re.compile(r'\b(href|src|action|srcset|content|url)\s*=\s*"([^"]*)"')
# 出现在**文本**里的地址（sitemap 的 <loc>、feed 的 <link>、llms.txt 的裸地址）。
# 只认 http(s) 和本站绝对路径，不碰正文里的普通斜杠。
URLTEXT = re.compile(r'https?://[^\s<>"\']+|/podcast/[^\s<>"\',)\]]+')
# data-hay **要跟着转**：卡片里的干草堆是单字形（本树的），跨字形交给懒加载
# 的 search.json（见 _retw_index）。这里曾经给它打洞不转 —— 于是繁体站的
# 卡片带着简体干草堆，搜**繁体**词 0 命中。静态断言看不见这个，
# 是在浏览器里搜「半導體」拿到 0 才发现的。

# 干草堆里两种字形之间的分隔符。build.py 有一份同样的常量（它在 opencc
# 缺席时也要能跑，不能反过来 import 这里），守护 `HaystackSeparatorIsShared`
# 盯着两份必须相等。
HAY_SEP = " \u2016 "
_HAN_RUN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")

# 注意 sources/ **不在**这里：它虽然名字像数据目录，但 build.py 往
# sources/index.html 写的是一个真页面。第一版跳过了它，繁体站少一页 ——
# 而结构判据用的是同一份跳过表，两边一起漏，它看不见自己漏了什么。
# 所以下面 test_tw 里另有一条独立的「顶层该有哪些东西」断言，不依赖这张表。
# **en 必须在这里。** 这个脚本是整树走一遍做简→繁字形转换，而英文站是第三棵树
# ——转出来是"繁体化的英文站"，644 个页面的垃圾，而且 hreflang 和 canonical
# 全都指错。tw/ 自己在名单里是同一个道理（不能转自己的产物）。
SKIP_DIRS = {".git", ".github", "pipeline", "scripts", "tests", "data",
             "node_modules", "__pycache__", "tw", "en"}
SKIP_FILES = {"robots.txt", "CNAME", "LICENSE"}
# **assets 三棵树共用一份。** 原来整个目录被复制进 tw/（17 MB：字体、
# 192 张封面、192 张卡片变体），而两份的差别只有 CSS 注释被转成了繁体——
# 236 行注释，换来仓库里多背 17 MB，还让同一张图在两个 URL 下各缓存一次。
# 配套：_retarget 不重写 /podcast/assets/ 开头的地址（见那里的说明）。
SKIP_ASSET_DIR = "assets"
TEXT_EXT = {".html", ".js", ".json", ".txt", ".xml", ".css", ".svg"}
BIN_EXT = {".png", ".jpg", ".jpeg", ".ico", ".webp", ".gif", ".woff", ".woff2"}
# 这些文件里的地址在元素文本和裸行里，不是属性，得整体替换
URLFILE = {"sitemap.xml", "feed.xml", "llms.txt", "llms-full.txt", "search.json"}


def convert(text):
    if not text:
        return text
    out = _cc.convert(text)
    for a, b in FIX:
        out = out.replace(a, b)
    for a, b in POST:
        out = out.replace(a, b)
    for a, v in sorted((_review().get("fix") or {}).items()):
        out = out.replace(a, v["to"])
    return out


def contexts(text):
    """歧义字的三字上下文。三字而不是二字：分词错会造出合法的二字词
    （「明白髮生」里的「白髮」是正经词），二字白名单放它过就抓不到。"""
    out, n = [], len(text)
    for i, ch in enumerate(text):
        if ch in AMBIGUOUS:
            out.append((text[i - 1] if i else "　") + ch + (text[i + 1] if i + 1 < n else "　"))
    return out


def load_allow():
    ok = set(_review().get("ok") or {})
    if not os.path.exists(ALLOW):
        return ok
    with open(ALLOW, encoding="utf-8") as fh:
        return ok | {l.rstrip("\n") for l in fh if l.strip() and not l.startswith("#")}


def _protect(s):
    keep = []

    def stash(v):
        keep.append(v)
        return "%d" % (len(keep) - 1)

    def attr(m):
        name, val = m.group(1), m.group(2)
        if _urlish(val):
            return '%s="%s"' % (name, stash(val))
        return m.group(0)

    # **元素文本里的地址也要挡。** ATTR 那张表只管属性，而 sitemap 的 <loc>、
    # feed 的 <link>、llms.txt 里的地址都是**文本** —— 它们跟着转了字形，
    # 而 tw/ 下的页面目录是简体的（tw.py 不改目录名）。后果是繁体 sitemap
    # 里 418 条有 301 条指向不存在的目录、feed 59 条坏链，一直在线上：
    # 守护 NoBrokenInternalLinks 只查 HTML 的 href，而 href 是属性、被挡住了，
    # 所以从没报过。
    s = URLTEXT.sub(lambda m: stash(m.group(0)), s)
    return ATTR.sub(attr, s), keep


# 同域下的另外两个站。它们各归独立仓库，繁体版在各自站内：
#   主站繁体 = /tw/          品味繁体 = /skill/tw/
# 原来 _retarget 只改自己 base 底下的路径，跨站链接一律不动 —— 于是繁体
# 原声页上的「人类世界生存法则」指向**简体**主站。读者切了一次语言，
# 一点页脚就掉回简体，还得再切一次。
SISTER = {"/": "/tw/", "/skill/": "/skill/tw/"}


def _sister(val):
    """跨站地址：返回该指向的繁体地址；不是跨站就返回 None。"""
    for a, b in sorted(SISTER.items(), key=lambda kv: -len(kv[0])):
        if val == a:
            return b
        if a != "/" and val.startswith(a) and not val.startswith(b):
            return b + val[len(a):]
    return None


def _retarget_value(val, base):
    """一个地址该指向繁体树的哪里。属性、跳转目标、分享文本里的链接都走这一个。"""
    bare = (val.replace("https://ourword.ai", "", 1)
            if val.startswith("https://ourword.ai") else val)
    if not bare.startswith(base + "/") and bare != base:
        sis = _sister(bare)
        if sis is not None:
            # 只换路径那一截：val.replace(bare, …) 在 bare 是 "/" 时会换掉
            # "https://" 里的第一个斜杠，把主站根地址改成 "https:/tw//ourword.ai/"
            return val[:len(val) - len(bare)] + sis
    # 英文树是另一种语言，不是繁体树的子目录：/podcast/en/… 不许改成 /podcast/tw/en/…
    if bare.startswith(base + "/en/") or bare == base + "/en":
        return val
    # /podcast/assets/ 是三棵树共用的一份，不重写。它们要么带内容指纹
    # （site.css?v=…），要么文件名本身就是内容哈希（封面），所以共用不会
    # 拿到过期版本；而各复制一份的代价是 17 MB 和"同一张图缓存两次"。
    if val.startswith(base + "/assets/"):
        return val
    if val.startswith(base + "/") and not val.startswith(base + "/tw/"):
        val = base + "/tw" + val[len(base):]
    elif (val.startswith("https://ourword.ai" + base + "/")
          and "/tw/" not in val
          and not val.startswith("https://ourword.ai" + base + "/assets/")):
        val = val.replace("https://ourword.ai" + base + "/",
                          "https://ourword.ai" + base + "/tw/", 1)
    return val


# 不在属性里、但读者真会被送去的地址：跳转页的 refresh 和 location.replace，
# 以及分享文本末尾那条链接。原来它们全都原样留着简体地址 ——
# 繁体页复制出去的分享文本指向简体站（1117 页），繁体短链跳到简体正文（941 页）。
# 属性表 ATTR 管不到它们：refresh 的值以 "0;url=" 开头，location.replace 在脚本
# 文本里，分享文本整段是给人读的字、链接只是末尾一截。
_REFRESH = re.compile(r'(http-equiv="refresh" content="\d+;\s*url=)([^"]+)(")')
_JSREDIR = re.compile(r'(location\.replace\(")([^"]+)("\))')
_SHARETEXT = re.compile(r'(data-share-text=")([^"]*)(")')
# JSON-LD 里的地址。ATTR 要求 `名="…"`，JSON 写的是 `"名": "…"`，一个都匹配不上；
# _protect 又把里面的地址当裸地址挡住不转字形 —— 于是繁体页的结构化数据原样
# 指着简体版：941 页的面包屑「首頁」、每一集的 url 和 @id、信源的 url，
# 而同一页的 canonical 是 /podcast/tw/…（2026-09-26 审计查出）。
# **只改这几个键**，不是所有字符串：以后要是有 translationOfWork 这种故意指向
# 简体版的键，不该被顺手改成指向自己。认不得的新键由守护
# StructuredDataStaysInItsOwnTree 扫所有字符串值兜住 —— 会红，不会静默。
_LDBLOCK = re.compile(r'(<script type="application/ld\+json">)(.*?)(</script>)', re.S)
_LDURL = re.compile(r'("(?:url|item|@id|urlTemplate)":\s*")([^"\\]*)(")')


def _ld_value(val, base):
    """JSON-LD 只改本站（base 底下）的地址。跨站的 https://ourword.ai/ 是
    publisher 那个 Organization 的标识，三个版本得是同一个出版方 ——
    按 SISTER 改成 /tw/ 就成了另一个。页面上给人点的链接才该去繁体主站。"""
    if val.startswith(("https://ourword.ai" + base + "/", base + "/")):
        return _retarget_value(val, base)
    return val


def _retarget(s, base):
    def one(m):
        return '%s="%s"' % (m.group(1), _retarget_value(m.group(2), base))

    holes = []
    s = re.sub(r'<link rel="alternate" hreflang[^>]*>',
               lambda m: holes.append(m.group(0)) or "%d" % (len(holes) - 1), s)
    s = ATTR.sub(lambda m: one(m) if _urlish(m.group(2)) else m.group(0), s)
    s = _REFRESH.sub(lambda m: m.group(1) + _retarget_value(m.group(2), base) + m.group(3), s)
    s = _JSREDIR.sub(lambda m: m.group(1) + _retarget_value(m.group(2), base) + m.group(3), s)
    s = _SHARETEXT.sub(lambda m: m.group(1) + URLTEXT.sub(
        lambda u: _retarget_value(u.group(0), base), m.group(2)) + m.group(3), s)
    s = _LDBLOCK.sub(lambda m: m.group(1) + _LDURL.sub(
        lambda u: u.group(1) + _ld_value(u.group(2), base) + u.group(3), m.group(2)) + m.group(3), s)
    return re.sub("(\\d+)", lambda m: holes[int(m.group(1))], s)


# "## Other editions" 到下一个 "## " 之间是**故意的跨版本链接**，
# 那一段的 URL 指向别的语言树，不能被 /tw/ 重写。段界由 build.py 生成，
# 两边的守护测试盯着这个约定（DiscoveryMustCoverEveryLanguageTree）。
_XED = re.compile(r"(^## Other editions$.*?)(?=^## |\Z)", re.S | re.M)


def _protect_cross_edition(s):
    holes = []

    def punch(m):
        holes.append(m.group(1))
        return "\x00XED%d\x00" % (len(holes) - 1)

    return _XED.sub(punch, s), holes


def _restore_cross_edition(s, holes):
    for i, txt in enumerate(holes):
        s = s.replace("\x00XED%d\x00" % i, txt)
    return s


def _retw_index(s):
    """繁体树的搜索索引：从**简体那份**重建 —— 正文转繁，简体原文接在后面。

    这份索引只用来匹配，从不显示，所以两种字形都装着最省事。

    **slug 必须保持简体。** tw/ 下的页面目录名和卡片 href 都是简体的
    （tw.py 不改目录名，href 又被 _protect 挡住），而 JSON 里的 s 是裸文本、
    会跟着 convert 转成繁体 —— 于是 deep[slug] 一条都对不上，
    **繁体站的深层全文搜索一直是死的**，不只是跨字形搜不到。
    在浏览器里搜「供应链」拿到 0（而索引里有 17 行含它）才发现的。

    所以这里不用转过的那份，直接拿简体那份重建。
    """
    import json as _json
    try:
        src = _json.loads(open(os.path.join(ROOT, "search.json"),
                               encoding="utf-8").read())
    except Exception:
        return s                     # 读不到就原样放过，别把索引搞坏
    rows = []
    for r in src:
        simp_full = r["h"].split(HAY_SEP, 1)[0]
        # 追加的那半和简体树那半**同样构造**：只取汉字段、取同样长度。
        # 整段简体正文接上的话 /tw/ 的索引会从 2.4 MB 涨到 4.4 MB。
        budget = len(r["h"].split(HAY_SEP, 1)[1]) if HAY_SEP in r["h"] else 0
        h = convert(simp_full)
        if budget:
            h += HAY_SEP + " ".join(_HAN_RUN.findall(simp_full))[:budget]
        rows.append({"s": r["s"], "h": h})
    return _json.dumps(rows, ensure_ascii=False, separators=(",", ":"))

def build(base="/podcast"):
    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    n_t = n_b = 0
    for dp, dn, fn in os.walk(ROOT):
        rel = os.path.relpath(dp, ROOT)
        if set(rel.split(os.sep)) & SKIP_DIRS:
            dn[:] = []
            continue
        # **点目录一律不进。** 这里原来只挡 SKIP_DIRS，于是 .claude/ 和
        # .cache/ 被整个抄进了繁体树——.cache/tr/ 里是第三方文稿（版权原因
        # 绝不能进公开仓库），而它们是 .json，正好在拷贝白名单里。
        # 唯一拦住它们的是 .gitignore，那是一层，不是判据：繁体树是
        # **已发布站点**的字形转换，不是工作目录的镜像。
        dn[:] = [d for d in dn if d not in SKIP_DIRS and not d.startswith(".")
                 and not (rel == "." and d == SKIP_ASSET_DIR)]
        for f in fn:
            if f in SKIP_FILES or f.startswith("."):
                continue
            ext = os.path.splitext(f)[1].lower()
            src = os.path.join(dp, f)
            dst = os.path.join(OUT, os.path.relpath(src, ROOT))
            if ext in TEXT_EXT:
                s = open(src, encoding="utf-8").read()
                if f.endswith(".html"):
                    s = re.sub(r'<html([^>]*)\blang="[^"]*"', r'<html\1lang="zh-Hant"', s, count=1)
                    if 'lang="zh-Hant"' not in s:
                        s = re.sub(r"<html\b", '<html lang="zh-Hant"', s, count=1)
                kept, keep = _protect(s)
                kept = convert(kept)
                s = re.sub("(\\d+)", lambda m: keep[int(m.group(1))], kept)
                if f == "search.json":
                    s = _retw_index(s)
                if f == "hot.json" or re.match(r"cards-\d+\.json$", f):
                    # JSON 包着的卡片 HTML：引号转义成了 \"，ATTR 正则一个都匹配不上 ——
                    # 繁体站滑下来补进的卡片、「热门」名单，原来全链回简体站（2026-09-25 查出）。
                    # 解开、逐条改链接、再包回去。
                    s = _json.dumps([_retarget(x, base) for x in _json.loads(s)], ensure_ascii=False)
                else:
                    s = _retarget(s, base)
                if f in URLFILE:
                    # **跨版本链接不许被改。** 这里是一记无条件全局替换，
                    # 它把 llms.txt 里「Other editions」段落也改了：
                    # 简体那条变成指向自己，English 那条变成 /podcast/tw/en/
                    # ——一个不存在的 URL。答案引擎照着它就找不到别的版本。
                    s, xed = _protect_cross_edition(s)
                    s = s.replace("https://ourword.ai" + base + "/",
                                  "https://ourword.ai" + base + "/tw/")
                    s = s.replace(base + "/tw/tw/", base + "/tw/")
                    s = _restore_cross_edition(s, xed)
                for a, b in FONT:
                    s = s.replace(a, b)
                for a, b in LOCALE:
                    s = s.replace(a, b)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                open(dst, "w", encoding="utf-8").write(s)
                n_t += 1
            elif ext in BIN_EXT:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                n_b += 1
    return n_t, n_b


if __name__ == "__main__":
    # 原来没有这一段：`python3 pipeline/tw.py` 什么也不做、还退出 0。
    # 我自己就被骗过——以为繁体树重建了，其实是 build.py 顺手建的。
    # 静默空转还报成功的脚本，比报错的脚本更危险。
    t, b = build()
    print(f"繁体站 {OUT}/：{t} 个文本文件，{b} 个二进制文件")
