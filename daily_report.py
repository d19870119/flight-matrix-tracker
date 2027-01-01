"""每日机票比价日报
成都(CTU/TFU) -> 巴黎戴高乐(CDG) 往返，2027 年 8 月 7 日前后出发、7-10 天行程。
用 Playwright 打开 Trip.com 往返搜索页，抓取各航司最低价，组成对比表后发邮件。
"""

import asyncio
import datetime
import json
import os
import random
import re
import smtplib
import time
import ssl
import sys
import traceback
from email.message import EmailMessage

from playwright.async_api import async_playwright

ORIGIN, DEST = "ctu", "cdg"

# (出发日, 返程日, 标签) —— 每日只跑 8 月 7 日出发的 4 种行程，压住请求量避免被风控
CORE_PAIRS = [
    ("2027-08-07", "2027-08-13", "7天"),
    ("2027-08-07", "2027-08-14", "8天"),
    ("2027-08-07", "2027-08-15", "9天"),
    ("2027-08-07", "2027-08-16", "10天 基准"),
]
# 前后各挪一天做弹性对比，请求量翻倍容易被风控，用 EXTEND_DAYS=1 才启用
NEIGHBOR_PAIRS = [
    ("2027-08-06", "2027-08-14", "8天（早一天走）"),
    ("2027-08-06", "2027-08-15", "9天（早一天走）"),
    ("2027-08-08", "2027-08-15", "8天（晚一天走）"),
    ("2027-08-08", "2027-08-16", "9天（晚一天走）"),
]
PAIRS = CORE_PAIRS + NEIGHBOR_PAIRS if os.environ.get("EXTEND_DAYS") == "1" else CORE_PAIRS
BASE_PAIR = ("2027-08-07", "2027-08-16")

# 反风控参数：每组最多尝试次数、组间隔、退避基数、整轮时间预算（秒）
ATTEMPTS = int(os.environ.get("ATTEMPTS", "3"))
GAP_SECONDS = float(os.environ.get("GAP_SECONDS", "25"))
BACKOFF_BASE = float(os.environ.get("BACKOFF_BASE", "45"))
DEADLINE_SECONDS = float(os.environ.get("DEADLINE_SECONDS", "1320"))

# 只跑某一天出发的组合，用于分批抓取（例如 DEP_FILTER=2027-08-07）
if os.environ.get("DEP_FILTER"):
    PAIRS = [p for p in PAIRS if p[0] == os.environ["DEP_FILTER"]]

URL = (
    "https://www.trip.com/flights/showfarefirst?dcity={o}&acity={d}"
    "&ddate={dep}&rdate={ret}&triptype=rt&class=y&quantity=1"
    "&locale=zh-CN&curr=CNY"
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

STOP_WORDS = {
    "included", "Round-trip", "One-way", "Select", "Cheapest", "Best",
    "Nonstop", "1 stop", "2 stops", "3 stops", "Baggage",
    "Carry-on baggage included", "Checked baggage included",
}


def parse_page(text):
    """返回 (最低价, 报价列表)。报价列表按 (航司, 起降时间) 去重。"""
    cheapest = None
    m = re.search(r"Create price alert[\s\S]{0,400}?CNY ([\d,]+)", text)
    if m:
        cheapest = int(m.group(1).replace(",", ""))

    lines = [ln.strip() for ln in text.splitlines()]
    offers, seen = [], set()
    for i, ln in enumerate(lines):
        if not re.fullmatch(r"CNY [\d,]+", ln):
            continue
        if i + 1 >= len(lines) or lines[i + 1] != "Round-trip":
            continue
        price = int(ln[4:].replace(",", ""))
        back = lines[max(0, i - 14):i]

        # 用「总时长」(如 "17h 5m") 作锚点，往前拿航司/起飞时间，往后拿中转与到达时间
        dur_idx = None
        for j in range(len(back) - 1, -1, -1):
            x = back[j]
            if re.match(r"^\d+h", x) and " in " not in x:
                dur_idx = j
                break

        airline = dep_time = arr_time = dur = layover = None
        if dur_idx is not None:
            dur = back[dur_idx]
            if dur_idx >= 2 and re.fullmatch(r"\d{2}:\d{2}", back[dur_idx - 2]):
                dep_time = back[dur_idx - 2]
            seg = back[dur_idx + 1: dur_idx + 5]
            lay_raw = next((x for x in seg if re.match(r"^\d+h", x) and " in " in x), None)
            if lay_raw:
                layover = "转机 " + lay_raw
            elif any(x == "Nonstop" for x in seg):
                layover = "直飞"
            arr_time = next((x for x in seg if re.fullmatch(r"\d{2}:\d{2}", x)), None)
            if dur_idx >= 3:
                cand = back[dur_idx - 3]
                if re.search(r"[a-z]", cand) and cand not in STOP_WORDS:
                    airline = cand

        if airline is None:
            for x in reversed(back):
                if (
                    re.search(r"[a-z]", x)
                    and len(x) <= 48
                    and x not in STOP_WORDS
                    and not re.match(r"^\d+h", x)
                ):
                    airline = x
                    break

        key = (airline, dep_time, dur)
        if key in seen:
            continue
        seen.add(key)
        offers.append({
            "price": price,
            "airline": airline,
            "dep": dep_time,
            "arr": arr_time,
            "dur": dur,
            "lay": layover,
        })
    return cheapest, offers


def agg_by_airline(offers):
    """每个航司取最低价 + 该方案的关键时间信息。"""
    best = {}
    for o in offers:
        a = o["airline"] or "未识别"
        if a not in best or o["price"] < best[a]["price"]:
            best[a] = o
    rows = [
        {
            "airline": k,
            "price": v["price"],
            "dep": v.get("dep"),
            "arr": v.get("arr"),
            "dur": v.get("dur"),
            "lay": v.get("lay"),
        }
        for k, v in best.items()
    ]
    rows.sort(key=lambda r: r["price"])
    return rows


CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache_results.json")


def load_cache():
    if not os.path.exists(CACHE):
        return {}
    try:
        with open(CACHE, encoding="utf-8") as fh:
            return {(d["dep"], d["ret"]): d for d in json.load(fh)}
    except Exception:  # noqa: BLE001
        return {}


def save_cache(cache):
    with open(CACHE, "w", encoding="utf-8") as fh:
        json.dump(list(cache.values()), fh, ensure_ascii=False, indent=1)


async def scrape_all(browser):
    cache = load_cache()
    results = []
    start = time.monotonic()
    ctx = await browser.new_context(
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=UA,
        viewport={"width": 1400, "height": 1000},
    )
    page = await ctx.new_page()
    # 先访问首页，拿到正常 cookie，再进搜索页，降低被 WAF 直接拦的概率
    try:
        await page.goto("https://www.trip.com/flights", wait_until="domcontentloaded",
                        timeout=60000)
        await page.wait_for_timeout(4000)
        print("warmup ok", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"warmup failed: {type(exc).__name__}", flush=True)

    for idx, (dep, ret, label) in enumerate(PAIRS):
        hit = cache.get((dep, ret))
        if (
            hit
            and isinstance(hit.get("cheapest"), int)
            and os.environ.get("FORCE_REFRESH") != "1"
        ):
            hit["label"] = label
            results.append(hit)
            print(f"[{dep}->{ret}] 用缓存 {hit['cheapest']}", flush=True)
            continue
        if time.monotonic() - start > DEADLINE_SECONDS:
            info = {"dep": dep, "ret": ret, "label": label, "cheapest": None,
                    "airlines": [], "error": "本次运行时间已到上限，跳过"}
            results.append(info)
            print(f"[{dep}->{ret}] 跳过（超出时间预算）", flush=True)
            continue

        url = URL.format(o=ORIGIN, d=DEST, dep=dep, ret=ret)
        info = {"dep": dep, "ret": ret, "label": label,
                "cheapest": None, "airlines": [], "error": None}
        attempt = 0
        last_text, last_title = "", ""
        while attempt < ATTEMPTS and info["cheapest"] is None:
            attempt += 1
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=90000)
                await page.wait_for_timeout(12000)
                text = await page.inner_text("body")
                cheapest, offers = parse_page(text)
                last_text = text
                last_title = await page.title()

                if cheapest is None:
                    await page.wait_for_timeout(6000)
                    await page.mouse.wheel(0, 1500)
                    await page.wait_for_timeout(3000)
                    text = await page.inner_text("body")
                    cheapest, offers = parse_page(text)
                    last_text = text

                if cheapest is not None:
                    info["cheapest"] = cheapest
                    info["airlines"] = agg_by_airline(offers)
                    print(f"[{dep}->{ret}] cheapest={cheapest} "
                          f"airlines={len(info['airlines'])} 第{attempt}次", flush=True)
                    break

                blocked = "whaleguard" in last_text.lower()
                print(f"[{dep}->{ret}] 第{attempt}次未取到价格 风控={blocked}", flush=True)
                if attempt < ATTEMPTS:
                    wait = BACKOFF_BASE * attempt + random.uniform(5, 15)
                    print(f"[{dep}->{ret}] 退避 {wait:.0f}s 后重试", flush=True)
                    await page.wait_for_timeout(wait * 1000)
                    try:
                        await page.goto("https://www.trip.com/flights",
                                        wait_until="domcontentloaded", timeout=60000)
                        await page.wait_for_timeout(4000)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                info["error"] = f"{type(exc).__name__}: {exc}"
                print(f"[{dep}->{ret}] 第{attempt}次 FAIL {info['error']}", flush=True)
                if attempt < ATTEMPTS:
                    await page.wait_for_timeout(BACKOFF_BASE * attempt * 1000)

        if info["cheapest"] is None and not info["error"]:
            info["error"] = f"未解析到价格 title={last_title!r} head={last_text[:160]!r}"
        results.append(info)
        if isinstance(info.get("cheapest"), int):
            cache[(dep, ret)] = info
            save_cache(cache)
        if idx < len(PAIRS) - 1:
            print(f"组间隔 {GAP_SECONDS:.0f}s", flush=True)
            await page.wait_for_timeout(GAP_SECONDS * 1000)
    await ctx.close()
    return results


def fmt_cny(v):
    return f"{v:,}" if isinstance(v, int) else "—"


def build_html(results):
    today = datetime.date.today().strftime("%Y-%m-%d")
    base = next((r for r in results if (r["dep"], r["ret"]) == BASE_PAIR), None)

    valid = [r for r in results if isinstance(r["cheapest"], int)]
    overall = min(valid, key=lambda r: r["cheapest"]) if valid else None

    table1 = ""
    for r in sorted(results, key=lambda x: (x["cheapest"] is None, x["cheapest"] or 0)):
        best = r["airlines"][0] if r["airlines"] else {}
        air = best.get("airline") or "—"
        dur = best.get("dur") or "—"
        note = r["error"] or ""
        table1 += (
            f"<tr><td>{r['dep']}</td><td>{r['ret']}</td><td>{r['label']}</td>"
            f"<td style='text-align:right;font-weight:700'>{fmt_cny(r['cheapest'])}</td>"
            f"<td>{dur}</td><td>{air}</td>"
            f"<td style='color:#999;font-size:12px'>{note}</td></tr>"
        )

    table2 = ""
    if base and base["airlines"]:
        for a in base["airlines"]:
            seq = ""
            if a.get("dep") or a.get("arr"):
                seq = f"{a.get('dep') or '—'} → {a.get('arr') or '—'}"
            table2 += (
                f"<tr><td>{a['airline']}</td>"
                f"<td style='text-align:right;font-weight:700'>{fmt_cny(a['price'])}</td>"
                f"<td>{a.get('dur') or '—'}</td>"
                f"<td style='font-size:12px'>{a.get('lay') or '—'}</td>"
                f"<td style='font-size:12px'>{seq}</td></tr>"
            )
    else:
        table2 = "<tr><td colspan='5'>本次未抓到航司明细</td></tr>"

    head = (
        "成都 ⇄ 巴黎戴高乐 往返 · 每日比价日报<br>"
        f"<span style='font-weight:400;font-size:13px'>生成时间：{today}（北京时间）｜"
        "行程口径：2027 年 8 月 7 日前后出发，往返 7–10 天，含转机</span>"
    )
    if overall:
        head += (
            f"<p style='margin:14px 0;font-size:15px'>当前全窗口最低："
            f"<b style='color:#c0392b;font-size:20px'>¥{overall['cheapest']:,}</b>"
            f"（{overall['dep']} 出发 → {overall['ret']} 返程）</p>"
        )

    return f"""<html><body style="font-family:-apple-system,'Microsoft YaHei',sans-serif;color:#222">
<div style="max-width:760px;margin:0 auto">
<h2 style="font-size:18px;margin:0 0 6px">{head}</h2>

<h3 style="font-size:15px;margin:22px 0 8px">一、各套日期最低价</h3>
<table cellspacing="0" cellpadding="8" style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e5e5e5">
<thead><tr style="background:#f6f6f6;text-align:left">
<th>出发</th><th>返程</th><th>行程</th><th style="text-align:right">最低价(元)</th><th>总时长</th><th>航司</th><th>备注</th>
</tr></thead><tbody>{table1}</tbody></table>

<h3 style="font-size:15px;margin:22px 0 8px">二、基准行程 {BASE_PAIR[0]} → {BASE_PAIR[1]} 各航司横向对比</h3>
<table cellspacing="0" cellpadding="8" style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e5e5e5">
<thead><tr style="background:#f6f6f6;text-align:left">
<th>航司</th><th style="text-align:right">最低价(元)</th><th>总时长</th><th>中转</th><th>去程起降</th>
</tr></thead><tbody>{table2}</tbody></table>

<p style="font-size:12px;color:#888;margin-top:20px;line-height:1.7">
数据来源：Trip.com 往返搜索页实时抓取，取当日该日期组合的最低可售价。<br>
成都—巴黎无直飞，所有方案均含转机；最低价舱位可能只含手提行李，托运行李需另购。<br>
价格随时变动，以实际下单页面为准。本邮件每个交易日自动发送一次。
</p>
</div></body></html>"""


def send_mail(subject, html):
    sender = os.environ.get("EMAIL_SENDER", "")
    auth = os.environ.get("EMAIL_AUTH_CODE", "")
    recipient = os.environ.get("EMAIL_RECIPIENT") or sender
    server = os.environ.get("SMTP_SERVER") or "smtp.qq.com"
    try:
        port = int(os.environ.get("SMTP_PORT") or 465)
    except ValueError:
        port = 465

    if not (sender and auth):
        raise RuntimeError("缺少 EMAIL_SENDER / EMAIL_AUTH_CODE 环境变量")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content("请使用支持 HTML 的邮件客户端查看比价表。")
    msg.add_alternative(html, subtype="html")

    attempts = [(port, port == 465)]
    if port == 465:
        attempts.append((587, False))
    else:
        attempts.append((465, True))

    last = None
    for p, use_ssl in attempts:
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                with smtplib.SMTP_SSL(server, p, context=ctx, timeout=40) as s:
                    s.login(sender, auth)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(server, p, timeout=40) as s:
                    s.ehlo()
                    s.starttls(context=ssl.create_default_context())
                    s.login(sender, auth)
                    s.send_message(msg)
            print(f"mail sent via {server}:{p} -> {recipient}", flush=True)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"mail via {server}:{p} failed: {type(exc).__name__}: {exc}", flush=True)
    raise RuntimeError(f"邮件全部发送失败: {last}")


async def launch_browser(pw):
    """优先用系统已装的 Chrome / Edge，避免下载 Playwright 自带浏览器。"""
    args = ["--no-sandbox", "--disable-dev-shm-usage", "--lang=zh-CN"]
    last = None
    for kwargs in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
        try:
            b = await pw.chromium.launch(headless=True, args=args, **kwargs)
            print(f"browser launched with {kwargs or 'bundled chromium'}", flush=True)
            return b
        except Exception as exc:  # noqa: BLE001
            last = exc
            print(f"launch {kwargs or 'bundled'} failed: {type(exc).__name__}", flush=True)
    raise RuntimeError(f"无法启动浏览器: {last}")


async def main():
    async with async_playwright() as pw:
        browser = await launch_browser(pw)
        try:
            results = await scrape_all(browser)
        finally:
            await browser.close()

    ok = [r for r in results if isinstance(r["cheapest"], int)]
    print(f"抓取完成：{len(ok)}/{len(results)} 组成功", flush=True)

    base_dbg = next((r for r in results if (r["dep"], r["ret"]) == BASE_PAIR), None)
    if base_dbg:
        print("BASE 明细：", [(a["airline"], a["price"], a["dur"], a["lay"])
                              for a in base_dbg["airlines"]], flush=True)

    html = build_html(results)
    today = datetime.date.today().strftime("%Y-%m-%d")
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"机票日报_{today}.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)
    print(f"报告已写入 {out}", flush=True)

    if ok:
        best = min(ok, key=lambda r: r["cheapest"])
        subject = (f"【机票日报 {today}】成都-巴黎 最低 ¥{best['cheapest']:,}"
                   f"（{best['dep']} 出发）")
    else:
        subject = f"【机票日报 {today}】本次抓取全失败，请查看日志"

    if os.environ.get("SKIP_MAIL") == "1":
        print("SKIP_MAIL=1，跳过发信", flush=True)
        return 0 if ok else 1

    send_mail(subject, html)

    if not ok:
        print("警告：所有日期组合都未抓到价格", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(1)
