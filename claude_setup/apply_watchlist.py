#!/usr/bin/env python3
"""私人追蹤名單比對與看板合成工具（只在私人 Claude 工作環境執行，絕不將私人名單上傳至公開倉庫）。

用途：
  1. 讀取公開倉庫產出的 radar_latest.json 與 30 日 board/*.json（可為本地檔案或 GitHub raw URL）
  2. 讀取使用者私人 watchlist.csv（目前預設空白，未來可隨時自行填入）
  3. 僅於私人執行環境標記「追蹤: 是/否」、補入追蹤股一般公告，並產生私人版看板 JSON 與日報 Markdown
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import urllib.request
from typing import Any

PAT_STOCK = re.compile(r"^[1-9]\d{3}$")
DEFAULT_RAW_BASE = "https://raw.githubusercontent.com/show11805/tw-corp-radar/main/data"
CAPITAL_CATS = {"可轉債", "現金增資", "私募", "減資", "併購", "庫藏股"}


def load_json_source(path_or_url: str, timeout: int = 30) -> Any:
    """從本地檔案路徑或 HTTPS URL 讀取 JSON（附系統 curl 備援以相容不同 OpenSSL 環境）。"""
    if not path_or_url.startswith(("http://", "https://")):
        with open(path_or_url, "r", encoding="utf-8") as f:
            return json.load(f)
    req = urllib.request.Request(path_or_url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        res = subprocess.run(
            ["curl", "-sS", "-L", "--max-time", str(timeout), path_or_url],
            capture_output=True,
            check=True,
        )
        return json.loads(res.stdout.decode("utf-8"))


def load_watchlist(csv_path: str | None) -> dict[str, str]:
    """讀取私人追蹤名單 CSV；若檔案不存在或僅有標題列則回傳空字典。"""
    if not csv_path or not os.path.exists(csv_path):
        return {}
    with open(csv_path, "rb") as f:
        raw_bytes = f.read()
    text = ""
    for enc in ("utf-8-sig", "utf-8", "cp950"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text.strip():
        return {}

    watch: dict[str, str] = {}
    reader = csv.reader(text.splitlines())
    rows = list(reader)
    if not rows:
        return {}
    header = [c.strip() for c in rows[0]]
    code_idx = 0
    name_idx = 1 if len(header) > 1 else 0
    for idx, col in enumerate(header):
        if col in ("代號", "股票代號", "code", "Code"):
            code_idx = idx
        elif col in ("公司", "名稱", "公司名稱", "name", "Name"):
            name_idx = idx
    start_row = 1 if any(k in "".join(header) for k in ("代號", "公司", "code", "name")) else 0
    for r in rows[start_row:]:
        if not r or code_idx >= len(r):
            continue
        code = r[code_idx].strip()
        if not PAT_STOCK.match(code):
            continue
        name = r[name_idx].strip() if name_idx < len(r) else ""
        watch[code] = name
    return watch


def _format_tags(item: dict[str, Any]) -> str:
    tags = []
    if item.get("note"):
        tags.append(str(item["note"]))
    if item.get("badge"):
        tags.append(str(item["badge"]))
    if item.get("above20") is True:
        tags.append("20MA線上")
    elif item.get("above20") is False:
        tags.append("20MA線下")
    return f"[{'·'.join(tags)}] " if tags else ""


def merge_board_rows(
    prev_rows: list[dict[str, Any]],
    new_rows: list[dict[str, Any]],
    keep_days: int = 30,
) -> list[dict[str, Any]]:
    """將公開看板最新日期列合併回既有 30 日歷史，依「日期」去重覆寫後保留最近 keep_days 天。"""
    if not prev_rows:
        return list(new_rows)
    new_dates = {str(r.get("日期") or "") for r in new_rows if r.get("日期")}
    merged = [dict(r) for r in prev_rows if str(r.get("日期") or "") not in new_dates] + [dict(r) for r in new_rows]
    days = sorted({str(r.get("日期") or "") for r in merged if r.get("日期")}, reverse=True)[:keep_days]
    day_set = set(days)
    return [r for r in merged if str(r.get("日期") or "") in day_set]


def apply_watchlist_to_boards(
    radar: dict[str, Any],
    events: list[dict[str, Any]],
    cats: list[dict[str, Any]],
    insider: list[dict[str, Any]],
    watchlist: dict[str, str],
    prev_events: list[dict[str, Any]] | None = None,
    prev_cats: list[dict[str, Any]] | None = None,
    prev_insider: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """合併歷史看板（若有）與最新公開看板資料，套用私人追蹤名單並補齊追蹤股一般重訊。"""
    events = merge_board_rows(prev_events or [], events)
    cats = merge_board_rows(prev_cats or [], cats)
    insider = merge_board_rows(prev_insider or [], insider)

    news_date = str(radar.get("news_date") or "")
    d_iso = f"{news_date[:4]}-{news_date[4:6]}-{news_date[6:]}" if len(news_date) == 8 else ""

    ev_out = []
    existing_today_keys: set[tuple[str, str]] = set()
    today_max_idx = 0
    for row in events:
        new_row = dict(row)
        code = str(new_row.get("代號") or "")
        new_row["追蹤"] = "是" if code in watchlist else "否"
        ev_out.append(new_row)
        if d_iso and new_row.get("日期") == d_iso:
            existing_today_keys.add((code, str(new_row.get("時間") or "")))
            seq = str(new_row.get("序號") or "").split("-")[-1]
            if seq.isdigit():
                today_max_idx = max(today_max_idx, int(seq))

    # 若追蹤股當日有非雜訊一般公告（例如法說會／營收），一併補進私人 events 看板
    if watchlist and d_iso:
        for item in radar.get("day_titles") or []:
            code = str(item.get("code") or "")
            if code not in watchlist or item.get("noise"):
                continue
            tm = str(item.get("time") or "")
            if (code, tm) in existing_today_keys:
                continue
            today_max_idx += 1
            cat = str(item.get("cat") or "其他")
            more_str = str(item.get("more") or "")
            is_cap = cat in CAPITAL_CATS or any(c in CAPITAL_CATS for c in more_str.split("、") if c)
            ev_out.append({
                "序號": f"{d_iso}-{today_max_idx:03d}",
                "日期": d_iso,
                "時間": tm,
                "代號": code,
                "公司": item.get("name") or watchlist.get(code) or "",
                "追蹤": "是",
                "資本事件": "是" if is_cap else "否",
                "類別": cat,
                "主旨": f"{_format_tags(item)}{item.get('subj', '')}",
            })
            existing_today_keys.add((code, tm))

    # 讓同日追蹤標的列排序優先
    ev_out.sort(key=lambda r: (r.get("日期", ""), 1 if r.get("追蹤") == "是" else 0, r.get("時間", "")), reverse=True)

    ins_out = []
    for row in insider:
        new_row = dict(row)
        code = str(new_row.get("代號") or "")
        new_row["追蹤"] = "是" if code in watchlist else "否"
        ins_out.append(new_row)
    ins_out.sort(key=lambda r: (r.get("日期", ""), 1 if r.get("追蹤") == "是" else 0, r.get("股數") or 0), reverse=True)

    cats_out = sorted(list(cats), key=lambda r: (r.get("日期", ""), r.get("則數") or 0), reverse=True)
    return ev_out, cats_out, ins_out


def render_private_report(radar: dict[str, Any], watchlist: dict[str, str]) -> tuple[str, str]:
    """產出極簡私人每日摘要 Markdown 與純繁中推播通知文案。"""
    news_date = str(radar.get("news_date") or "未知日期")
    ins_date = str(radar.get("insider_date") or news_date)
    cnt = radar.get("counts") or {}
    day_titles = radar.get("day_titles") or []
    insider_alerts = radar.get("insider_alerts") or []
    pledge_hl = radar.get("pledge_highlights") or {}

    watch_news = [x for x in day_titles if x.get("code") in watchlist and not x.get("noise")]
    watch_ins = [x for x in insider_alerts if x.get("code") in watchlist]

    lines = [
        f"# 成長雷達｜重大訊息與內部人日報（{news_date}）",
        "",
        f"- **更新時間**：{radar.get('updated_taipei', '')}（台北）｜**重訊日**：`{news_date}`｜**內部人出表日**：`{ins_date}`",
        f"- **全市場總覽**：共 {cnt.get('total_news', 0)} 則重訊（過濾例行雜訊 {cnt.get('noise_filtered', 0)} 則），高訊號 {cnt.get('high_signal', 0)} 則（資本事件 {cnt.get('capital_events', 0)}、自結獲利 {cnt.get('self_eps', 0)}、擴產大單 {cnt.get('capex_orders', 0)}、風險警訊 {cnt.get('risk_alerts', 0)}）；內部人轉讓 {cnt.get('insider_transfers', 0)} 筆（**A級 {cnt.get('insider_grade_a', 0)} 筆**）。",
        f"- **永久資料庫**：公開 GitHub 累積 `{radar.get('total_archive_days', 0)}` 日 CSV（`show11805/tw-corp-radar`）。",
        "",
        "## 1. 私人追蹤名單命中",
    ]
    if not watchlist:
        lines.append("- *目前追蹤名單（`watchlist.csv`）為空白，僅顯示全市場精選雷達；未來隨時於私人專案編輯該檔即可自動命中並標記 `★`。*")
    elif not watch_news and not watch_ins:
        lines.append(f"- 今日追蹤名單（共 {len(watchlist)} 檔）無非雜訊重大訊息或內部人轉讓申報。")
    else:
        for x in watch_news:
            chg = f" {x['chg_pct']:+.2f}%" if x.get("chg_pct") is not None else ""
            ma = "｜站20MA" if x.get("above20") is True else ("｜破20MA" if x.get("above20") is False else "")
            badge = f"｜{x['badge']}" if x.get("badge") else ""
            note = f"｜{x['note']}" if x.get("note") else ""
            lines.append(f"- **★ {x['code']} {x['name']}**（{x['cat']}・{x['time']}{chg}{ma}{badge}{note}）：{x['subj']}")
        for x in watch_ins:
            imp = f"｜衝擊 {x['impact_days']} 日均量" if x.get("impact_days") is not None else ""
            lines.append(f"- **★ 內部人 {x['code']} {x['name']}** [{x['grade']}・{x['method_type']}] {x['role']} {x['person']} 申讓 {x['lots']} 張{imp}")

    lines.extend(["", "## 2. 全市場高價值催化與警訊精選"])
    cat_groups = [
        ("自結獲利", "自結獲利（含注意股自結 EPS 萃取）"),
        ("擴產與大單", "擴產、資本支出與大單"),
        ("風險警訊", "風險與治理警訊"),
    ]
    any_hl = False
    for cat_key, heading in cat_groups:
        items = [x for x in (radar.get("high_signal_highlights") or []) if x.get("cat") == cat_key][:8]
        if items:
            any_hl = True
            lines.append(f"### {heading}")
            for x in items:
                star = "★ " if x.get("code") in watchlist else ""
                note = f" [{x['note']}]" if x.get("note") else ""
                badge = f" [{x['badge']}]" if x.get("badge") else ""
                lines.append(f"- {star}`{x['code']}` {x['name']}{note}{badge}：{x['subj']}")
    cap_items = [x for x in (radar.get("high_signal_highlights") or []) if x.get("cat") in CAPITAL_CATS][:10]
    if cap_items:
        any_hl = True
        lines.append("### 真資本事件（可轉債／現增／併購／私募／庫藏股／減資）")
        for x in cap_items:
            star = "★ " if x.get("code") in watchlist else ""
            ma = "｜站20MA" if x.get("above20") is True else ("｜破20MA" if x.get("above20") is False else "")
            lines.append(f"- {star}`{x['code']}` {x['name']}（{x['cat']}{ma}）：{x['subj']}")
    if not any_hl:
        lines.append("- 本日無高訊號催化或風險警訊事件。")

    lines.extend(["", "## 3. 內部人轉讓申報分級（優先顯示 A / B 級）"])
    ab_ins = [x for x in insider_alerts if x.get("grade") in ("A級", "B級")][:15]
    if ab_ins:
        for x in ab_ins:
            star = "★ " if x.get("code") in watchlist else ""
            imp = f"｜衝擊 {x['impact_days']} 日量" if x.get("impact_days") is not None else ""
            cap = f"｜股本 {x['capital_pct']}%" if x.get("capital_pct") is not None else ""
            plg = f"｜董監設質 {x['pledge_pct']}%" if x.get("pledge_pct") is not None and x["pledge_pct"] >= 30 else ""
            ma = "｜站20MA" if x.get("above20") is True else ("｜破20MA" if x.get("above20") is False else "")
            lines.append(f"- **{x['grade']}** {star}`{x['code']}` {x['name']}：{x['role']} {x['person']}（{x['method_type']} {x['lots']} 張{imp}{cap}{plg}{ma}）")
    else:
        lines.append(f"- 本期共 {len(insider_alerts)} 筆轉讓申報，皆屬低衝擊 C 級（如信託／贈與／極小量）。")

    ym = pledge_hl.get("ym")
    if ym:
        lines.extend(["", f"## 4. 月度董監持股設質快報（資料年月：{ym}）"])
        add_top = (pledge_hl.get("insider_add_top") or [])[:5]
        high_plg = (pledge_hl.get("high_pledge_top") or [])[:5]
        if add_top:
            adds = "、".join(f"{x['code']} {x['name']}(+{x['chg_lots']}張)" for x in add_top)
            lines.append(f"- **董監月增張前段**：{adds}")
        if high_plg:
            plgs = "、".join(f"{x['code']} {x['name']}({x['pledge_pct']}%)" for x in high_plg)
            lines.append(f"- **全體設質偏高參考**：{plgs}")

    report_md = "\n".join(lines).strip() + "\n"
    push_msg = (
        f"成長雷達 {news_date}｜重訊 {cnt.get('total_news', 0)} 則（高訊號 {cnt.get('high_signal', 0)}、自結EPS {cnt.get('self_eps', 0)}、風險 {cnt.get('risk_alerts', 0)}）"
        f"；內部人轉讓 {cnt.get('insider_transfers', 0)} 筆（A級 {cnt.get('insider_grade_a', 0)} 筆）"
        f"；追蹤命中 {len(watch_news) + len(watch_ins)} 筆。"
    )
    return report_md, push_msg


def main() -> None:
    ap = argparse.ArgumentParser(description="私人追蹤名單比對與看板合成工具")
    ap.add_argument("--radar-json", default=f"{DEFAULT_RAW_BASE}/radar_latest.json")
    ap.add_argument("--board-base", default=f"{DEFAULT_RAW_BASE}/board")
    ap.add_argument("--watchlist", default="watchlist.csv")
    ap.add_argument("--prev-board-dir", default="", help="選填：既有 BOARD 舊檔資料夾（含 events.json/cats.json/insider.json）供 30 日去重合併")
    ap.add_argument("--out-dir", default="private_out")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    radar = load_json_source(args.radar_json)
    base = args.board_base.rstrip("/")
    sep = "/" if base.startswith(("http://", "https://")) else os.sep
    events = load_json_source(f"{base}{sep}events.json")
    cats = load_json_source(f"{base}{sep}cats.json")
    insider = load_json_source(f"{base}{sep}insider.json")
    prev_events, prev_cats, prev_insider = [], [], []
    if args.prev_board_dir and os.path.isdir(args.prev_board_dir):
        for fn, target in (("events.json", prev_events), ("cats.json", prev_cats), ("insider.json", prev_insider)):
            fp = os.path.join(args.prev_board_dir, fn)
            if os.path.exists(fp):
                loaded = load_json_source(fp)
                if isinstance(loaded, list):
                    target.extend(loaded)
    watchlist = load_watchlist(args.watchlist)

    ev_out, cats_out, ins_out = apply_watchlist_to_boards(
        radar, events, cats, insider, watchlist,
        prev_events=prev_events, prev_cats=prev_cats, prev_insider=prev_insider,
    )
    for fn, obj in (("events.json", ev_out), ("cats.json", cats_out), ("insider.json", ins_out)):
        with open(os.path.join(args.out_dir, fn), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    report_md, push_msg = render_private_report(radar, watchlist)
    news_date = str(radar.get("news_date") or "latest")
    with open(os.path.join(args.out_dir, f"私人摘要_{news_date}.md"), "w", encoding="utf-8") as f:
        f.write(report_md)
    with open(os.path.join(args.out_dir, "push_summary.txt"), "w", encoding="utf-8") as f:
        f.write(push_msg + "\n")

    print(json.dumps({
        "news_date": news_date,
        "watchlist_count": len(watchlist),
        "events_rows": len(ev_out),
        "cats_rows": len(cats_out),
        "insider_rows": len(ins_out),
        "push_summary": push_msg,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
