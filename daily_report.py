"""每日机票比价日报
成都(CTU/TFU) -> 巴黎戴高乐(CDG) 往返，7-8 月内出发、7-10 天行程。
用 Playwright 打开 Trip.com 往返搜索页，抓取各航司最低价，组成对比表后发邮件。
"""

import asyncio
import datetime
import os
import re
import smtplib
import ssl
import sys
import traceback
from email.message import EmailMessage

from playwright.async_api import async_playwright

ORIGIN, DEST = "ctu", "cdg"

# (出发日, 返程日, 标签)
PAIRS = [
    ("2027-07-01", "2027-07-08", "7天 基准"),
    ("2027-07-01", "2027-07-10", "9天"),
    ("2027-07-03", "2027-07-12", "9天"),
    ("2027-07-17", "2027-07-26", "9天"),
    ("2027-08-07", "2027-08-16", "9天"),
    ("2027-08-21", "2027-08-30", "9天"),
]
BASE_PAIR = ("2027-07-01", "2027-07-08")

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
        back = lines[max(0, i - 12):i]
        times = re.findall(r"\d{2}:\d{2}", " ".join(back))

        airline = None
        ti = next((j for j, x in enumerate(back) if re.fullmatch(r"\d{2}:\d{2}", x)), None)
        if ti is not None and ti >= 1:
            cand = back[ti - 1]
            if re.search(r"[A-Za-z]", cand) and len(cand) <= 48 and cand not in STOP_WORDS:
                airline = cand
        if airline is None:
            for x in back:
                if (
                    re.search(r"[A-Za-z]", x)
                    and len(x) <= 48
                    and x not in STOP_WORDS
                    and not re.fullmatch(r"\d{2}:\d{2}", x)
                ):
                    airline = x

        key = (airline, tuple(times[-4:]))
        if key in seen:
            continue
        seen.add(key)
        offers.append({"price": price, "airline": airline, "times": times[-4:]})
    return cheapest, offers


def agg_by_airline(offers):
    """每个航司取最低价 + 该方案的关键时间信息。"""
    best = {}
    for o in offers:
        a = o["airline"] or "未识别"
        if a not in best or o["price"] < best[a]["price"]:
            best[a] = o
    rows = [{"airline": k, **v} for k, v in best.items()]
    rows.sort(key=lambda r: r["price"])
    return rows


async def scrape_all(browser):
    results = []
    ctx = await browser.new_context(
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=UA,
        viewport={"width": 1400, "height": 1000},
    )
    page = await ctx.new_page()
    for dep, ret, label in PAIRS:
        url = URL.format(o=ORIGIN, d=DEST, dep=dep, ret=ret)
        info = {"dep": dep, "ret": ret, "label": label,
                "cheapest": None, "airlines": [], "error": None}
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=90000)
            await page.wait_for_timeout(11000)
            text = await page.inner_text("body")
            cheapest, offers = parse_page(text)

            if cheapest is None:
                await page.wait_for_timeout(7000)
                await page.mouse.wheel(0, 1500)
                await page.wait_for_timeout(3000)
                text = await page.inner_text("body")
                cheapest, offers = parse_page(text)

            if cheapest is None:
                title = await page.title()
                info["error"] = f"未解析到价格 title={title!r} head={text[:160]!r}"
            info["cheapest"] = cheapest
            info["airlines"] = agg_by_airline(offers)
            print(f"[{dep}->{ret}] cheapest={cheapest} airlines={len(info['airlines'])}",
                  flush=True)
        except Exception as exc:  # noqa: BLE001
            info["error"] = f"{type(exc).__name__}: {exc}"
            print(f"[{dep}->{ret}] FAIL {info['error']}", flush=True)
        results.append(info)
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
        air = r["airlines"][0]["airline"] if r["airlines"] else "—"
        note = r["error"] or ""
        table1 += (
            f"<tr><td>{r['dep']}</td><td>{r['ret']}</td><td>{r['label']}</td>"
            f"<td style='text-align:right;font-weight:700'>{fmt_cny(r['cheapest'])}</td>"
            f"<td>{air}</td><td style='color:#999;font-size:12px'>{note}</td></tr>"
        )

    table2 = ""
    if base and base["airlines"]:
        for a in base["airlines"]:
            times = a.get("times") or []
            seq = " → ".join(times[:2]) if times else ""
            table2 += (
                f"<tr><td>{a['airline']}</td>"
                f"<td style='text-align:right;font-weight:700'>{fmt_cny(a['price'])}</td>"
                f"<td style='font-size:12px'>{seq}</td></tr>"
            )
    else:
        table2 = "<tr><td colspan='3'>本次未抓到航司明细</td></tr>"

    head = (
        "成都 ⇄ 巴黎戴高乐 往返 · 每日比价日报<br>"
        f"<span style='font-weight:400;font-size:13px'>生成时间：{today}（北京时间）｜"
        "行程口径：2027 年 7–8 月内出发，往返 7–10 天，含转机</span>"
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
<th>出发</th><th>返程</th><th>行程</th><th style="text-align:right">最低价(元)</th><th>航司</th><th>备注</th>
</tr></thead><tbody>{table1}</tbody></table>

<h3 style="font-size:15px;margin:22px 0 8px">二、基准行程 {BASE_PAIR[0]} → {BASE_PAIR[1]} 各航司横向对比</h3>
<table cellspacing="0" cellpadding="8" style="width:100%;border-collapse:collapse;font-size:13px;border:1px solid #e5e5e5">
<thead><tr style="background:#f6f6f6;text-align:left">
<th>航司</th><th style="text-align:right">最低价(元)</th><th>起降时间</th>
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


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--lang=zh-CN"],
        )
        try:
            results = await scrape_all(browser)
        finally:
            await browser.close()

    ok = [r for r in results if isinstance(r["cheapest"], int)]
    print(f"抓取完成：{len(ok)}/{len(results)} 组成功", flush=True)

    html = build_html(results)
    today = datetime.date.today().strftime("%Y-%m-%d")
    if ok:
        best = min(ok, key=lambda r: r["cheapest"])
        subject = (f"【机票日报 {today}】成都-巴黎 最低 ¥{best['cheapest']:,}"
                   f"（{best['dep']} 出发）")
    else:
        subject = f"【机票日报 {today}】本次抓取全失败，请查看日志"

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
