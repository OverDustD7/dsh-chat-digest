# -*- coding: utf-8 -*-
"""将聊天中的文章卡片与本地正文对照，并记录正文状态。

按日期运行时读取本地缓存。可加 --fetch 尝试取得缺失的正文。
产出为 output/days/<date>_articles.md。
"""
import datetime as dt
import hashlib
import io
import json
import os
from profile_paths import profile_root
PROFILE = profile_root()
import re
import subprocess
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE_PIPE = os.path.join(os.path.dirname(HERE), "pipeline")   # A35：取数脚本在 <插件目录>/pipeline（原来指 <agent 根>/scripts，A34 后那里不存在）
TZ = dt.timezone(dt.timedelta(hours=8))
ART = os.path.join(PROFILE, "output", "window", "articles")
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S)
URL_RE = re.compile(r"<url>(.*?)</url>", re.S)
ANY_URL = re.compile(r"https?://mp\.weixin\.qq\.com/[^\s\"'<>\\)）】]+")
SRC_LINE = re.compile(r"^- 来源：(\S+)", re.M)
# 引用消息（refermsg）里也带 <title>/<url> —— 不剥掉就会把"拍了拍""颇像一位故人"当成文章卡片
REFER = re.compile(r"<refermsg>.*?</refermsg>", re.S)
# 无链接卡片里，标题含这些词才可能是"要填的表/要参加的活动"
CARDKW = r"统计|问卷|报名|登记|接龙|投票|表|培训|直播|团购|讲座|课程|活动|申请|拍卖|开学"


def urlkey(u):
    """把微信文章 URL 归一成可比的键：优先 (__biz, mid, idx, sn)，否则 /s/<id> 段。"""
    u = u.replace("&amp;", "&").strip()
    biz = re.search(r"__biz=([^&]+)", u)
    mid = re.search(r"mid=(\d+)", u)
    idx = re.search(r"idx=(\d+)", u)
    sn = re.search(r"sn=([0-9a-fA-F]+)", u)
    if biz and mid and idx and sn:
        return "b%s_m%s_i%s_s%s" % (biz.group(1), mid.group(1), idx.group(1), sn.group(1))
    m = re.search(r"/s/([A-Za-z0-9_-]{10,})", u)
    return "s_" + m.group(1) if m else u[:80]


def local_index():
    """本地已抓正文：键 -> (文件名, 字符数)。"""
    idx = {}
    if not os.path.isdir(ART):
        return idx
    for name in sorted(os.listdir(ART)):
        if not name.endswith(".md"):
            continue
        p = os.path.join(ART, name)
        try:
            t = io.open(p, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        m = SRC_LINE.search(t)
        if m:
            idx.setdefault(urlkey(m.group(1)), (name, len(t)))
    return idx


def fetch_body(card, date):
    # The whole normalized key matters: articles from the same account can share a long prefix.
    key = hashlib.sha256(card["key"].encode("utf-8")).hexdigest()[:24]
    out = os.path.join(ART, "_day_%s_%s.md" % (date, key))
    try:
        result = subprocess.run(
            ["node", os.path.join(HERE_PIPE, "fetch_article.mjs"), card["url"], out],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        )
    except subprocess.TimeoutExpired:
        return None, "联网抓取超时"
    except OSError:
        return None, "抓取程序启动失败"
    if result.returncode == 3 and "[fetch] BLOCKED: WeChat verification page" in result.stderr:
        return None, "微信返回验证页"
    if result.returncode == 4 and "[fetch] NO_BODY:" in result.stderr:
        return None, "已获取页面，未提取到正文"
    if result.returncode:
        status = re.search(r"(?m)^\[fetch\] HTTP (\d{3})$", result.stderr)
        return None, "联网抓取失败（HTTP %s）" % status.group(1) if status else "联网抓取失败"
    try:
        with io.open(out, encoding="utf-8") as f:
            size = len(f.read())
    except (OSError, UnicodeError):
        return None, "正文文件不可读取"
    if not size:
        return None, "正文文件为空"
    return (os.path.basename(out), size), "取得正文（%d 字符）" % size


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    do_fetch = "--fetch" in sys.argv
    DATE = args[0] if args else dt.datetime.now(TZ).strftime("%Y-%m-%d")
    try:
        __import__("datetime").datetime.strptime(DATE, "%Y-%m-%d")
    except Exception:
        raise SystemExit("day_articles.py: 日期参数必须是 YYYY-MM-DD，收到 %r" % (DATE,))
    src = os.path.join(PROFILE, "output", "days", "%s.jsonl" % DATE)
    if not os.path.exists(src):
        print("缺 %s" % src)
        return 1

    cards = []          # 带标题 + 有链接的卡片（真文章）
    nolink = []         # 只有标题、没有 http 链接（小程序/表单/直播分享等）
    plain = []          # 只有裸链接
    for line in io.open(src, encoding="utf-8", errors="replace"):
        line = line.strip()
        if not line:
            continue
        j = json.loads(line)
        orig = j.get("raw") or ""                     # 原始（含 refermsg）
        raw = REFER.sub("", orig)                     # 剥掉引用后，才是"本条自己的卡片"
        blob = raw + " " + (j.get("text") or "")
        rec = {"ts": int(j.get("ts") or 0), "chat": (j.get("chat_name") or j.get("chat") or "?").strip(),
               "who": (j.get("sender_name") or j.get("sender") or "").strip()}
        tm = TITLE_RE.search(raw)                     # 标题只从非引用部分取
        um = URL_RE.search(raw)
        # 真卡片一定包在 <appmsg> 里；拍一拍/系统提示的 <title> 不算（否则清单会被闲聊塞满）
        if tm and "<appmsg" in raw and not re.search(r"拍了拍|撤回", tm.group(1)):
            u = (um.group(1).replace("&amp;", "&").strip() if um else "")
            rm = REFER.search(orig)                   # ★引用要从**原始** raw 里找
            # 引用块里的标题是**转义**的（&lt;title&gt;尺码统计&lt;/title&gt;）→ 先反转义再取
            rt = TITLE_RE.search(rm.group(0).replace("&lt;", "<").replace("&gt;", ">")) if rm else None
            item = dict(rec, title=re.sub(r"\s+", " ", tm.group(1)).strip()[:120], url=u,
                        quoted=re.sub(r"\s+", " ", rt.group(1)).strip()[:60] if rt else "")
            if u.startswith("http"):
                cards.append(item)
            elif item["quoted"] or re.search(CARDKW, item["title"]):
                nolink.append(item)      # 只留"引用了某张卡"或"标题像表单/活动"的
            continue
        for u in dict.fromkeys(ANY_URL.findall(blob)):
            plain.append(dict(rec, title="", url=u))

    idx = local_index()
    seen, uniq = set(), []
    for c in cards:
        k = urlkey(c["url"]) if c["url"] else "t_" + c["title"][:40]
        if k in seen:
            continue
        seen.add(k)
        c["key"] = k
        c["local"] = idx.get(k)
        c["fetch_status"] = "本轮未尝试联网"
        uniq.append(c)

    fetched = []
    if do_fetch:
        for c in uniq:
            if c["local"] or not c["url"]:
                continue
            c["local"], c["fetch_status"] = fetch_body(c, DATE)
            if c["local"]:
                idx[c["key"]] = c["local"]
            fetched.append((c["title"] or c["url"][:60], c["fetch_status"]))

    out = os.path.join(PROFILE, "output", "days", "%s_articles.md" % DATE)
    with io.open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# %s 当天文章/卡片清单（提炼前**必查**：有正文的必须读，别只读群消息）\n\n" % DATE)
        f.write("> 本地正文目录：`output\\window\\articles\\`（历史上抓过的都在这里；**先查它再考虑联网**）\n")
        f.write("> 对影响待办、日期或报名条件的关键链接，可单独抓取正文。"
                "按实际状态回报，只在明确标为「微信返回验证页」时报告验证拦截。\n\n")
        f.write("## 一、带标题的文章卡片（%d 篇去重后）\n\n" % len(uniq))
        if not uniq:
            f.write("- （无）\n")
        for c in sorted(uniq, key=lambda x: x["ts"]):
            h = dt.datetime.fromtimestamp(c["ts"], TZ).strftime("%H:%M")
            loc = ("有正文：`output\\window\\articles\\%s`（%d 字符）" % c["local"]
                   if c["local"] else "本地无正文（%s）" % c["fetch_status"])
            f.write("- %s [%s] %s：**%s**\n" % (h, c["chat"][:16], c["who"][:10] or "未知来源", c["title"]))
            f.write("  - **%s**\n" % loc)
            if c["url"]:
                f.write("  - %s\n" % c["url"])
        f.write("\n## 二、有标题但无 http 链接的卡片（小程序 / 表单 / 直播分享；**这类常是「要填的表」**）\n\n")
        if not nolink:
            f.write("- （无）\n")
        for c in sorted(nolink, key=lambda x: x["ts"])[:20]:
            h = dt.datetime.fromtimestamp(c["ts"], TZ).strftime("%H:%M")
            q = ("（引用：%s）" % c["quoted"]) if c.get("quoted") else ""
            f.write("- %s [%s] %s：**%s**%s\n" % (h, c["chat"][:16], c["who"][:10], c["title"], q))
        f.write("\n## 三、只出现裸链接的（%d 条，未标题化）\n\n" % len(plain))
        if not plain:
            f.write("- （无）\n")
        for c in sorted(plain, key=lambda x: x["ts"])[:40]:
            h = dt.datetime.fromtimestamp(c["ts"], TZ).strftime("%H:%M")
            hit = idx.get(urlkey(c["url"]))
            f.write("- %s [%s] %s：%s%s\n" % (h, c["chat"][:16], c["who"][:10], c["url"][:110],
                                              ("（有正文：%s）" % hit[0]) if hit else ""))
    miss = sum(1 for c in uniq if not c["local"])
    print("%s ｜ 卡片 %d 篇（本地有正文 %d / 缺 %d）｜ 裸链 %d 条 → %s"
          % (DATE, len(uniq), len(uniq) - miss, miss, len(plain), out))
    for t, r in fetched:
        print("   fetch: %s -> %s" % (t[:50], r))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
