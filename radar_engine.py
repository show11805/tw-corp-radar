#!/usr/bin/env python3
"""成長雷達｜公開市場重大訊息、內部人申讓分級與月度持股設質引擎（純 Python stdlib，無任何私人名單與金鑰）。

用法：
  python3 radar_engine.py --data-dir data
  python3 radar_engine.py --data-dir data --skip-pledge
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.request
from typing import Any

TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8), name="Asia/Taipei")
PAT_STOCK = re.compile(r"^[1-9]\d{3}$")

SRC = {
    "重大訊息_上市": "https://openapi.twse.com.tw/v1/opendata/t187ap04_L",
    "重大訊息_上櫃": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O",
    "轉讓申報_上市": "https://openapi.twse.com.tw/v1/opendata/t187ap12_L",
    "轉讓申報_上櫃": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap12_O",
    "未轉讓_上市": "https://openapi.twse.com.tw/v1/opendata/t187ap13_L",
    "未轉讓_上櫃": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap13_O",
}
URL_TWSE_DAY = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
URL_TWSE_CO = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
URL_TPEX_CO = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
URL_TWSE_HOLD = "https://openapi.twse.com.tw/v1/opendata/t187ap11_L"
URL_TPEX_HOLD = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap11_O"
URL_PULSE_PUBLIC = "https://raw.githubusercontent.com/show11805/market-pulse-public/main/pulse_latest.json"

# 優先識別為自結獲利的文字條件（即便伴隨注意交易資訊也必須保留為高價值訊號）
RE_SELF_EPS_HINT = re.compile(r"(自結.{0,20}(?:損益|獲利|盈餘|EPS|每股))|(?:達公布注意交易資訊標準.{0,40}(?:自結|財務資訊|每股盈餘))")
RE_EPS_VAL = re.compile(r"(?:每股(?:稅後)?(?:盈餘|虧損)|EPS)[為：:\s約]*(-?\d+(?:\.\d+)?)\s*元?", re.I)

# 純行政例行或偽陽性雜訊規則（仍留存於每日原始 CSV，但在高訊號看板與推播時降噪）
NOISE_PATTERNS = [
    re.compile(r"達公布注意交易資訊標準"),
    re.compile(r"轉換價格調整|重設轉換價格"),
    re.compile(r"召開.{0,10}股東(?:常|臨時)會|股東會紀念品|停止過戶"),
    re.compile(r"更換股務代理|變更股務代理|股務代理機構"),
    re.compile(r"更正.{0,12}(?:公告|申報|誤繕)|補充公告.{0,12}誤植"),
    re.compile(r"資金貸與|背書保證.{0,20}達(?:處理準則|標準)"),
    re.compile(r"取得或處分有價證券.{0,20}(?:理財|基金|債券型)"),
]

# 專家級事件分類（依優先序比對）
CATS = [
    ("自結獲利", r"自結.{0,20}(?:損益|獲利|盈餘|每股盈餘|EPS)|單月自結"),
    ("風險警訊", r"會計師.{0,8}(?:更換|異動|辭任|終止)|(?:財務|會計|稽核)主管.{0,6}(?:辭任|異動|解任)|停工|火災|勒索軟體|資安事件|退票|跳票|違約|重編財報"),
    ("擴產與大單", r"資本支出|新建廠房|擴建|擴廠|購置.{0,10}(?:機器設備|土地|廠房)|取得.{0,10}(?:機器設備|不動產|廠房)|簽訂.{0,10}合約|取得.{0,10}訂單|得標"),
    ("可轉債", r"轉換公司債|轉\(交\)換公司債|可轉換|海外可轉|可轉債"),
    ("現金增資", r"現金增資|辦理增資|發行新股"),
    ("私募", r"私募"),
    ("減資", r"減資|減少資本|銷除股份|彌補虧損"),
    ("併購", r"合併(?!財務|報表|營收|報告|損益|營業|自結)|收購|併購|股份轉換|分割|公開收購|取得.{0,20}股權|處分.{0,20}股權|策略聯盟"),
    ("庫藏股", r"買回本公司股份|庫藏股"),
    ("法說會", r"法人說明會|法說會|第12款"),
    ("股利", r"股利|配息|除權|除息"),
    ("財報與營收", r"財務報告|財務報表|營業收入|營收"),
    ("董監與經理人", r"董事長|總經理|董事會|經理人|發言人|辭任|解任|異動"),
]

CAPITAL_CATS = {"可轉債", "現金增資", "私募", "減資", "併購", "庫藏股"}
HIGH_SIGNAL_CATS = CAPITAL_CATS | {"自結獲利", "風險警訊", "擴產與大單"}
SIGNAL_POLARITY = {
    "自結獲利": "催化",
    "擴產與大單": "催化",
    "庫藏股": "催化",
    "併購": "催化",
    "風險警訊": "風險",
    "私募": "風險",
    "減資": "風險",
    "現金增資": "中性",
    "可轉債": "中性",
}
BOARD_KEEP_DAYS = 30


def fetch_json(url: str, timeout: int = 45, tries: int = 3) -> Any:
    """下載 JSON 並自動剝除 UTF-8 BOM；urllib 失敗時改以系統 curl（維持完整 TLS 驗證）。"""
    last_err: Exception | None = None
    for idx in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0 (TWCorpRadar/2.0)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8-sig", errors="replace").lstrip("\ufeff")
            if not raw.strip() or raw.lstrip()[:1] == "<":
                return []
            return json.loads(raw)
        except Exception as exc:
            last_err = exc
            try:
                res = subprocess.run(
                    ["curl", "-sS", "-L", "-m", str(timeout), "-A", "Mozilla/5.0", url],
                    capture_output=True,
                    text=True,
                    encoding="utf-8-sig",
                    errors="replace",
                )
                txt = (res.stdout or "").lstrip("\ufeff").strip()
                if res.returncode == 0:
                    if not txt or txt.startswith("<"):
                        return []
                    return json.loads(txt)
            except Exception as curl_exc:
                last_err = curl_exc
        if idx < tries - 1:
            time.sleep(8 * (idx + 1))
    raise RuntimeError(f"抓取失敗 ({url}): {last_err}")


def to_float(v: Any) -> float | None:
    try:
        s = str(v).replace(",", "").replace("%", "").strip()
        if not s or s in ("--", "-", "N/A", "."):
            return None
        return float(s)
    except Exception:
        return None


def ad_date(d: Any) -> str:
    """民國 7 碼（如 1151204）或含斜線日期轉西元 YYYYMMDD。"""
    s = re.sub(r"\D", "", str(d or ""))
    if len(s) == 7:
        return f"{int(s[:3]) + 1911:04d}{s[3:5]}{s[5:7]}"
    if len(s) == 8 and s.startswith("20"):
        return s
    return str(d or "").strip()


def norm_row(r: dict[str, Any]) -> dict[str, Any]:
    out = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in r.items()}
    out["代號"] = str(out.pop("公司代號", None) or out.pop("SecuritiesCompanyCode", "") or "").strip()
    out["公司"] = str(out.pop("公司名稱", None) or out.pop("CompanyName", "") or "").strip()
    if "Date" in out:
        out["出表日期"] = out.pop("Date")
    return out


def is_noise_news(subj: str, desc: str) -> bool:
    """判斷是否為純行政或注意通知雜訊；若含自結獲利數字則不視為雜訊。"""
    combined = f"{subj} {desc[:400]}"
    if RE_SELF_EPS_HINT.search(combined):
        return False
    return any(p.search(subj) for p in NOISE_PATTERNS)


def classify_news(subj: str, desc: str) -> tuple[str, list[str], bool, str]:
    """回傳 (主類別, 其他命中列表, 是否雜訊, 補充萃取標籤)。"""
    noise = is_noise_news(subj, desc)
    snippet = desc[:300]
    if RE_SELF_EPS_HINT.search(f"{subj} {desc[:400]}"):
        m = RE_EPS_VAL.search(f"{subj} {desc[:500]}")
        note = f"自結EPS {m.group(1)}元" if m else "公告自結財務"
        return "自結獲利", [], False, note

    hits = [name for name, pat in CATS if re.search(pat, subj)]
    if not hits:
        hits = [name for name, pat in CATS if re.search(pat, snippet)]

    if noise:
        cat = "行政例行"
        more = [h for h in hits if h not in CAPITAL_CATS]  # 避免注意交易通知被誤歸為可轉債資本事件
    else:
        cat = hits[0] if hits else "其他"
        more = hits[1:]
    return cat, more, noise, ""


def classify_transfer_method(method: str) -> str:
    m = str(method or "").strip()
    if "信託" in m or "贈與" in m:
        return "信託／贈與"
    if "鉅額" in m or "盤後" in m:
        return "鉅額／盤後"
    if "洽特定人" in m or "特定人" in m:
        return "洽特定人"
    if "一般" in m:
        return "一般交易"
    return m[:12] if m else "其他"


def grade_insider_filing(
    method_type: str,
    sell_lots: float | None,
    impact_days: float | None,
    capital_pct: float | None,
    role: str,
) -> str:
    """內部人申報三級分級：A級(高衝擊)、B級(中度關注)、C級(信託/贈與或低衝擊)。"""
    if method_type == "信託／贈與":
        return "C級"
    if method_type == "一般交易":
        is_key_role = ("董事長" in role) or ("總經理" in role) or ("財務" in role)
        if (
            (impact_days is not None and impact_days >= 1.5)
            or (sell_lots is not None and sell_lots >= 1000)
            or (capital_pct is not None and capital_pct >= 0.3)
            or (is_key_role and sell_lots is not None and sell_lots >= 200)
        ):
            return "A級"
        return "B級"
    if sell_lots is not None and sell_lots >= 1000:
        return "B級"
    return "C級"


def update_vol20_cache(cache_path: str, ref_date: str) -> dict[str, dict[str, Any]]:
    """維護滾動 22 個交易日個股收盤價與成交張數快取，計算 20MA 位置與 20 日均量（全公開市場資料）。"""
    cache: dict[str, Any] = {"days": {}, "shares": {}}
    if os.path.exists(cache_path):
        try:
            with gzip.open(cache_path, "rt", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {"days": {}, "shares": {}}
    days: dict[str, dict[str, list[Any]]] = cache.get("days") or {}
    shares_map: dict[str, int] = cache.get("shares") or {}

    # 1) 更新已發行股數（上市 + 上櫃）
    for url, code_k, sh_k in (
        (URL_TWSE_CO, "公司代號", "已發行普通股數或TDR原股發行股數"),
        (URL_TPEX_CO, "SecuritiesCompanyCode", "IssuedCommonShares"),
    ):
        try:
            rows = fetch_json(url, timeout=35, tries=2)
            if isinstance(rows, list):
                for r in rows:
                    c = str(r.get(code_k) or "").strip()
                    if PAT_STOCK.match(c):
                        sh = to_float(r.get(sh_k))
                        if sh and sh > 0:
                            shares_map[c] = int(sh)
        except Exception:
            pass

    # 2) 上市最新一日（STOCK_DAY_ALL，成交量單位為股 → 轉成張）
    try:
        sda = fetch_json(URL_TWSE_DAY, timeout=35, tries=2)
        if isinstance(sda, list) and sda:
            d_tw = ad_date(sda[0].get("Date"))
            if re.fullmatch(r"\d{8}", d_tw):
                day_tw: dict[str, list[Any]] = days.get(d_tw, {})
                for r in sda:
                    c = str(r.get("Code") or "").strip()
                    if not PAT_STOCK.match(c):
                        continue
                    cl = to_float(r.get("ClosingPrice"))
                    ch = to_float(r.get("Change")) or 0.0
                    vol_lots = round((to_float(r.get("TradeVolume")) or 0.0) / 1000.0, 1)
                    if cl is not None and cl > 0:
                        prev_cl = cl - ch
                        chg_pct = round(ch / prev_cl * 100, 2) if prev_cl > 0 else 0.0
                        day_tw[c] = [round(cl, 2), vol_lots, chg_pct]
                days[d_tw] = day_tw
    except Exception:
        pass

    # 3) 上櫃近 22 個交易日自動補齊缺日（TPEx 對雲端友善，只補不在快取之交易日）
    try:
        end_dt = dt.date(int(ref_date[:4]), int(ref_date[4:6]), int(ref_date[6:8]))
    except Exception:
        end_dt = dt.datetime.now(TAIPEI_TZ).date()

    # 若今日是第一次初始化，最多補最近 30 個日曆天內的上櫃日（約 20~22 個交易日）
    have_tpex_days = sum(1 for d_k, mp in days.items() if any(c in mp for c in ("3081", "3105", "5347", "8299")))
    lookback = 32 if have_tpex_days < 18 else 3
    for offset in range(lookback):
        d_obj = end_dt - dt.timedelta(days=offset)
        if d_obj.weekday() >= 5:
            continue
        ds = f"{d_obj:%Y%m%d}"
        # 若該日已有大量上櫃樣本則跳過（僅 ref_date 當天一律更新一次）
        if ds in days and ds != ref_date and sum(1 for c in days[ds] if c in ("3081", "3105", "5347", "8299")) >= 2:
            continue
        try:
            url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?date={d_obj:%Y}%2F{d_obj:%m}%2F{d_obj:%d}&type=EW&response=json"
            j = fetch_json(url, timeout=20, tries=1)
            t0 = (j.get("tables") or [{}])[0] if isinstance(j, dict) else {}
            rows = t0.get("data") or []
            if rows:
                day_map = days.get(ds, {})
                for r in rows:
                    c = str(r[0]).strip()
                    if not PAT_STOCK.match(c):
                        continue
                    cl = to_float(r[2])
                    ch = to_float(r[3]) or 0.0
                    vol_lots = round((to_float(r[7]) or 0.0) / 1000.0, 1)
                    if cl is not None and cl > 0:
                        prev_cl = cl - ch
                        chg_pct = round(ch / prev_cl * 100, 2) if prev_cl > 0 else 0.0
                        day_map[c] = [round(cl, 2), vol_lots, chg_pct]
                days[ds] = day_map
            time.sleep(0.35)
        except Exception:
            pass

    # 只保留最近 22 個有資料之交易日
    keep_dates = sorted(days.keys())[-22:]
    days = {d: days[d] for d in keep_dates}
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with gzip.open(cache_path, "wt", encoding="utf-8") as f:
        json.dump({"days": days, "shares": shares_map}, f, ensure_ascii=False, separators=(",", ":"))

    # 彙算每檔最新個股狀態（close, chg_pct, ma20, above20, avg_vol20_lots, vol_days, issued_shares）
    stats: dict[str, dict[str, Any]] = {}
    all_codes = {c for d_k in keep_dates for c in days[d_k]}
    for c in all_codes:
        cls_list: list[float] = []
        vol_list: list[float] = []
        last_chg = None
        for d_k in keep_dates:
            item = days[d_k].get(c)
            if item and item[0] is not None:
                cls_list.append(float(item[0]))
                vol_list.append(float(item[1] or 0.0))
                last_chg = item[2]
        if not cls_list:
            continue
        last_cl = cls_list[-1]
        ma20 = round(sum(cls_list[-20:]) / 20, 2) if len(cls_list) >= 20 else None
        above20 = (last_cl > ma20) if ma20 is not None else None
        vol_win = vol_list[-20:]
        avg_vol = round(sum(vol_win) / len(vol_win), 1) if vol_win else None
        stats[c] = {
            "close": last_cl,
            "chg_pct": last_chg,
            "ma20": ma20,
            "above20": above20,
            "avg_vol20_lots": avg_vol,
            "vol_days": len(vol_win),
            "issued_shares": shares_map.get(c),
        }
    return stats


def update_pledge_cache(pledge_path: str, force_skip: bool = False) -> dict[str, Any]:
    """每月抓取全市場董監經理人持股實際異動與設質比例（t187ap11_L / mopsfin_t187ap11_O）。"""
    existing: dict[str, Any] = {}
    if os.path.exists(pledge_path):
        try:
            with open(pledge_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    if force_skip:
        return existing

    now_tp = dt.datetime.now(TAIPEI_TZ)
    last_checked = str(existing.get("checked_date") or "")
    # 若已有快取且在 5 天內檢查過、又不是初次建檔，則略過重複全表下載
    if existing.get("by_code") and last_checked:
        try:
            last_dt = dt.date.fromisoformat(last_checked)
            if (now_tp.date() - last_dt).days < 5 and not (now_tp.day >= 15 and existing.get("prev_checked_day", 0) < 15):
                return existing
        except Exception:
            pass

    agg: dict[str, dict[str, Any]] = {}
    ym_seen: list[str] = []
    for url, is_tpex in ((URL_TWSE_HOLD, False), (URL_TPEX_HOLD, True)):
        try:
            rows = fetch_json(url, timeout=45, tries=2)
            if not isinstance(rows, list):
                continue
            for r in rows:
                code = str(r.get("公司代號" if not is_tpex else "公司代號") or r.get("SecuritiesCompanyCode") or "").strip()
                if not PAT_STOCK.match(code):
                    continue
                name = str(r.get("公司名稱") or r.get("CompanyName") or "").strip()
                ym = str(r.get("資料年月") or "").strip()
                if ym:
                    ym_seen.append(ym)
                cur_h = to_float(r.get("目前持股")) or 0.0
                el_h = to_float(r.get("選任時持股") or r.get("選任時持股 ")) or 0.0
                plg = to_float(r.get("設質股數")) or 0.0
                rel_h = to_float(r.get("內部人關係人目前持股合計")) or 0.0
                rel_p = to_float(r.get("內部人關係人設質股數")) or 0.0
                ent = agg.setdefault(
                    code,
                    {"name": name, "held": 0.0, "elected": 0.0, "pledged": 0.0, "rel_held": 0.0, "rel_pledged": 0.0},
                )
                ent["held"] += cur_h
                ent["elected"] += el_h
                ent["pledged"] += plg
                ent["rel_held"] += rel_h
                ent["rel_pledged"] += rel_p
        except Exception:
            pass

    if not agg:
        return existing

    latest_ym = max(ym_seen) if ym_seen else str(existing.get("ym") or "")
    old_by_code = existing.get("by_code") or {}
    old_ym = str(existing.get("ym") or "")
    prev_snapshot = existing.get("prev_by_code") or {}
    # 當月資料年月真正推進時，把上一次的 by_code 退位成 prev_snapshot 來算月增減
    if old_ym and latest_ym and latest_ym != old_ym and old_by_code:
        prev_snapshot = old_by_code

    by_code: dict[str, dict[str, Any]] = {}
    high_pledge: list[dict[str, Any]] = []
    insider_add: list[dict[str, Any]] = []
    for c, ent in agg.items():
        tot_held = ent["held"] + ent["rel_held"]
        tot_plg = ent["pledged"] + ent["rel_pledged"]
        pledge_pct = round(tot_plg / tot_held * 100, 1) if tot_held > 0 else 0.0
        held_lots = round(ent["held"] / 1000.0, 1)
        prev_held_lots = (prev_snapshot.get(c) or {}).get("held_lots")
        mom_lots = round(held_lots - prev_held_lots, 1) if prev_held_lots is not None else None
        vs_elected_pct = round((ent["held"] / ent["elected"] - 1) * 100, 1) if ent["elected"] > 0 else None

        by_code[c] = {
            "name": ent["name"],
            "held_lots": held_lots,
            "pledge_pct": pledge_pct,
            "vs_elected_pct": vs_elected_pct,
            "mom_lots": mom_lots,
        }
        if pledge_pct >= 40.0 and tot_held >= 1_000_000:
            high_pledge.append({"code": c, "name": ent["name"], "pledge_pct": pledge_pct})
        if mom_lots is not None and mom_lots >= 200 and prev_held_lots and (mom_lots / prev_held_lots * 100) >= 1.0:
            insider_add.append({"code": c, "name": ent["name"], "mom_lots": mom_lots, "pledge_pct": pledge_pct})

    high_pledge.sort(key=lambda x: -x["pledge_pct"])
    insider_add.sort(key=lambda x: -x["mom_lots"])

    res = {
        "ym": latest_ym,
        "checked_date": now_tp.date().isoformat(),
        "prev_checked_day": now_tp.day,
        "total_companies": len(by_code),
        "high_pledge_top": high_pledge[:20],
        "insider_add_top": insider_add[:20],
        "by_code": by_code,
        "prev_by_code": {c: {"held_lots": v["held_lots"]} for c, v in prev_snapshot.items()} if prev_snapshot else {},
    }
    os.makedirs(os.path.dirname(pledge_path), exist_ok=True)
    with open(pledge_path, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, separators=(",", ":"))
    return res


def fetch_public_badges() -> tuple[set[str], set[str]]:
    """從公開 market-pulse-public 取得目前注意股與處置股清單，安全降級不阻塞。"""
    notice: set[str] = set()
    punish: set[str] = set()
    try:
        pulse = fetch_json(URL_PULSE_PUBLIC, timeout=12, tries=1)
        mops = (pulse or {}).get("tw_alerts_mops") or {}
        for x in mops.get("all_notice_items") or []:
            c = str((x or {}).get("code") or "").strip()
            if PAT_STOCK.match(c):
                notice.add(c)
        for x in mops.get("all_punish_items") or []:
            c = str((x or {}).get("code") or "").strip()
            if PAT_STOCK.match(c):
                punish.add(c)
    except Exception:
        pass
    return notice, punish


def merge_rolling_board(old: list[dict[str, Any]], new_rows: list[dict[str, Any]], date_iso: str, keep_days: int = BOARD_KEEP_DAYS) -> list[dict[str, Any]]:
    rows = [r for r in old if r.get("日期") != date_iso] + new_rows
    keep = sorted({r["日期"] for r in rows if r.get("日期")}, reverse=True)[:keep_days]
    keep_set = set(keep)
    return [r for r in rows if r.get("日期") in keep_set]


def load_json_list(path: str) -> list[dict[str, Any]]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                v = json.load(f)
            return v if isinstance(v, list) else []
        except Exception:
            pass
    return []


def run_pipeline(data_dir: str, skip_pledge: bool = False) -> dict[str, Any]:
    os.makedirs(data_dir, exist_ok=True)
    for sub in ("news", "insider", "board"):
        os.makedirs(os.path.join(data_dir, sub), exist_ok=True)

    raw_data: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    for k, u in SRC.items():
        try:
            rows = fetch_json(u, timeout=45, tries=3)
            raw_data[k] = [norm_row(x) for x in rows if isinstance(x, dict)]
        except Exception as exc:
            raw_data[k] = []
            errors.append(f"{k}:{type(exc).__name__}")

    # 計算新聞基準日期
    raw_news_dates = [
        ad_date(r.get("發言日期"))
        for mk in ("上市", "上櫃")
        for r in raw_data[f"重大訊息_{mk}"]
        if r.get("代號") and ad_date(r.get("發言日期"))
    ]
    raw_ins_dates = [
        ad_date(r.get("出表日期"))
        for kind in ("轉讓申報", "未轉讓")
        for mk in ("上市", "上櫃")
        for r in raw_data[f"{kind}_{mk}"]
        if ad_date(r.get("出表日期"))
    ]
    now_tp = dt.datetime.now(TAIPEI_TZ)
    news_date = max(raw_news_dates) if raw_news_dates else now_tp.strftime("%Y%m%d")
    ins_date = max(raw_ins_dates) if raw_ins_dates else news_date

    # 輔助快取：量價均量 + 月度董監設質 + 注意處置徽章
    vol_stats = update_vol20_cache(os.path.join(data_dir, "vol20_cache.json.gz"), news_date)
    pledge_data = update_pledge_cache(os.path.join(data_dir, "pledge_latest.json"), force_skip=skip_pledge)
    pledge_by_code = pledge_data.get("by_code") or {}
    notice_set, punish_set = fetch_public_badges()

    # 1) 處理重大訊息
    news_rows: list[dict[str, Any]] = []
    seen_news: set[tuple[str, str, str, str]] = set()
    for mk in ("上市", "上櫃"):
        for r in raw_data[f"重大訊息_{mk}"]:
            c = r.get("代號") or ""
            if not c or not PAT_STOCK.match(c):
                continue
            subj = re.sub(r"\s+", "", str(r.get("主旨") or ""))
            desc = str(r.get("說明") or "")
            f_dt = ad_date(r.get("發言日期"))
            f_tm = str(r.get("發言時間") or "").zfill(6)
            dedup = (c, f_dt, f_tm, subj[:60])
            if dedup in seen_news:
                continue
            seen_news.add(dedup)

            cat, more, noise, extra_note = classify_news(subj, desc)
            st = vol_stats.get(c) or {}
            pl = pledge_by_code.get(c) or {}
            badge = "處置" if c in punish_set else ("注意" if c in notice_set else "")

            news_rows.append({
                "市場": mk,
                "出表日期": ad_date(r.get("出表日期")),
                "發言日期": f_dt,
                "發言時間": f_tm,
                "代號": c,
                "公司": r.get("公司") or "",
                "事件類別": cat,
                "其他命中": "、".join(more),
                "訊號極性": SIGNAL_POLARITY.get(cat, "中性"),
                "雜訊過濾": "略過雜訊" if noise else "",
                "備註標籤": extra_note,
                "站上20MA": "是" if st.get("above20") is True else ("否" if st.get("above20") is False else ""),
                "最新漲跌%": f"{st['chg_pct']:+.2f}" if st.get("chg_pct") is not None else "",
                "警示徽章": badge,
                "董監設質%": f"{pl['pledge_pct']:.1f}" if pl.get("pledge_pct") is not None else "",
                "符合條款": str(r.get("符合條款") or ""),
                "事實發生日": ad_date(r.get("事實發生日")),
                "主旨": subj,
                "說明": desc,
            })

    # 2) 處理內部人申報（轉讓申報與未轉讓）
    ins_rows: list[dict[str, Any]] = []
    insider_alerts: list[dict[str, Any]] = []
    for kind in ("轉讓申報", "未轉讓"):
        for mk in ("上市", "上櫃"):
            for r in raw_data[f"{kind}_{mk}"]:
                c = r.get("代號") or ""
                if not c or not PAT_STOCK.match(c):
                    continue
                role = str(r.get("申報人身分") or r.get("申請人身分") or "").strip()
                person = str(r.get("姓名") or "").strip()
                raw_method = str(r.get("預定轉讓方式及股數-轉讓方式") or r.get("未轉讓理由") or "").strip()
                method_type = classify_transfer_method(raw_method) if kind == "轉讓申報" else "未轉讓"

                sh_raw = next(
                    (
                        str(v).replace(",", "").strip()
                        for k2, v in r.items()
                        if ("轉讓股數" in k2 or "預定轉讓總股數" in k2 or "未轉讓股數" in k2)
                        and to_float(v)
                        and (to_float(v) or 0) > 0
                    ),
                    "",
                )
                sell_shares = to_float(sh_raw) or 0.0
                sell_lots = round(sell_shares / 1000.0, 1) if sell_shares > 0 else 0.0

                self_held = to_float(r.get("目前持有股數-自有持股") or r.get("目前持股-自有持股") or r.get("目前持股自有持股"))
                self_sell_pct = round(sell_shares / self_held * 100, 1) if (self_held and self_held > 0 and sell_shares > 0) else None

                st = vol_stats.get(c) or {}
                pl = pledge_by_code.get(c) or {}
                avg_vol = st.get("avg_vol20_lots")
                impact_days = round(sell_lots / avg_vol, 2) if (avg_vol and avg_vol > 0 and sell_lots > 0) else None
                issued = st.get("issued_shares")
                capital_pct = round(sell_shares / issued * 100, 3) if (issued and issued > 0 and sell_shares > 0) else None

                grade = grade_insider_filing(method_type, sell_lots, impact_days, capital_pct, role) if kind == "轉讓申報" else "未轉讓"
                badge = "處置" if c in punish_set else ("注意" if c in notice_set else "")
                row = {
                    "類型": kind,
                    "市場": mk,
                    "出表日期": ad_date(r.get("出表日期")),
                    "代號": c,
                    "公司": r.get("公司") or "",
                    "分級": grade,
                    "方式分類": method_type,
                    "申報人身分": role,
                    "姓名": person,
                    "申讓張數": sell_lots if sell_lots > 0 else "",
                    "佔本人持股%": self_sell_pct if self_sell_pct is not None else "",
                    "佔股本%": capital_pct if capital_pct is not None else "",
                    "衝擊均量天數": impact_days if impact_days is not None else "",
                    "均量樣本日數": st.get("vol_days") or "",
                    "董監設質%": pl.get("pledge_pct") if pl.get("pledge_pct") is not None else "",
                    "站上20MA": "是" if st.get("above20") is True else ("否" if st.get("above20") is False else ""),
                    "警示徽章": badge,
                    "原始方式或理由": raw_method,
                }
                ins_rows.append(row)
                if kind == "轉讓申報":
                    insider_alerts.append({
                        "code": c,
                        "name": r.get("公司") or "",
                        "mkt": mk,
                        "date": ad_date(r.get("出表日期")),
                        "grade": grade,
                        "method_type": method_type,
                        "role": role,
                        "person": person,
                        "lots": sell_lots,
                        "self_sell_pct": self_sell_pct,
                        "capital_pct": capital_pct,
                        "impact_days": impact_days,
                        "vol_days": st.get("vol_days"),
                        "pledge_pct": pl.get("pledge_pct"),
                        "above20": st.get("above20"),
                        "chg_pct": st.get("chg_pct"),
                        "badge": badge,
                    })

    insider_alerts.sort(key=lambda x: ({"A級": 0, "B級": 1, "C級": 2}.get(x["grade"], 9), -(x["impact_days"] or 0.0), -x["lots"]))

    # 3) 永久 CSV 歸檔（只有在有實際重大訊息或有新申報時才寫檔與入索引）
    news_csv_path = os.path.join(data_dir, "news", f"news_{news_date}.csv")
    ins_csv_path = os.path.join(data_dir, "insider", f"insider_{ins_date}.csv")
    news_cols = ["市場", "出表日期", "發言日期", "發言時間", "代號", "公司", "事件類別", "其他命中", "訊號極性", "雜訊過濾", "備註標籤", "站上20MA", "最新漲跌%", "警示徽章", "董監設質%", "符合條款", "事實發生日", "主旨", "說明"]
    if news_rows:
        with open(news_csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=news_cols)
            w.writeheader()
            w.writerows(news_rows)
    ins_cols = ["類型", "市場", "出表日期", "代號", "公司", "分級", "方式分類", "申報人身分", "姓名", "申讓張數", "佔本人持股%", "佔股本%", "衝擊均量天數", "均量樣本日數", "董監設質%", "站上20MA", "警示徽章", "原始方式或理由"]
    if raw_ins_dates:
        with open(ins_csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=ins_cols)
            w.writeheader()
            w.writerows(ins_rows)

    # 更新 index.json
    index_path = os.path.join(data_dir, "index.json")
    idx_obj = {"updated": now_tp.strftime("%Y-%m-%d %H:%M"), "files": []}
    if os.path.exists(index_path):
        try:
            with open(index_path, "r", encoding="utf-8") as f:
                idx_obj = json.load(f)
        except Exception:
            pass
    files = idx_obj.get("files") or []
    if news_rows:
        with open(news_csv_path, "rb") as f:
            raw_bytes = f.read()
        entry = {
            "date": news_date,
            "file": f"data/news/news_{news_date}.csv",
            "insider_file": f"data/insider/insider_{ins_date}.csv",
            "rows": len(news_rows),
            "high_signal": sum(1 for r in news_rows if r["事件類別"] in HIGH_SIGNAL_CATS),
            "capital": sum(1 for r in news_rows if r["事件類別"] in CAPITAL_CATS),
            "insider_transfers": len(insider_alerts),
            "bytes": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest()[:16],
        }
        files = [x for x in files if x.get("date") != news_date] + [entry]
        files.sort(key=lambda x: x["date"], reverse=True)
        with open(index_path, "w", encoding="utf-8") as f:
            json.dump({"updated": now_tp.strftime("%Y-%m-%d %H:%M"), "files": files}, f, ensure_ascii=False, indent=1)

    # 4) 產出相容 BOARD 30 日滾動 JSON（data/board/*.json）
    d_iso = f"{news_date[:4]}-{news_date[4:6]}-{news_date[6:]}"
    ins_iso = f"{ins_date[:4]}-{ins_date[4:6]}-{ins_date[6:]}"
    ev_today: list[dict[str, Any]] = []
    ev_idx = 0
    for r in sorted(news_rows, key=lambda x: x["發言時間"], reverse=True):
        is_cap = r["事件類別"] in CAPITAL_CATS or any(c in CAPITAL_CATS for c in r["其他命中"].split("、"))
        is_sig = r["事件類別"] in HIGH_SIGNAL_CATS
        if is_cap or is_sig:
            ev_idx += 1
            tags = []
            if r["備註標籤"]:
                tags.append(r["備註標籤"])
            if r["警示徽章"]:
                tags.append(r["警示徽章"])
            if r["站上20MA"] == "是":
                tags.append("20MA線上")
            elif r["站上20MA"] == "否":
                tags.append("20MA線下")
            prefix = f"[{'·'.join(tags)}] " if tags else ""
            tm = r["發言時間"]
            ev_today.append({
                "序號": f"{d_iso}-{ev_idx:03d}",
                "日期": d_iso,
                "時間": f"{tm[:2]}:{tm[2:4]}",
                "代號": r["代號"],
                "公司": r["公司"],
                "追蹤": "否",
                "資本事件": "是" if is_cap else "否",
                "類別": r["事件類別"],
                "主旨": f"{prefix}{r['主旨']}",
            })

    # 若當日有重大訊息但無高訊號／資本事件（例如假日或平淡日），補入一般非雜訊公告以免看板該日無明細斷檔
    if not ev_today and news_rows:
        fallback_pool = [r for r in sorted(news_rows, key=lambda x: x["發言時間"], reverse=True) if not r["雜訊過濾"]]
        if not fallback_pool:
            fallback_pool = sorted(news_rows, key=lambda x: x["發言時間"], reverse=True)
        for r in fallback_pool[:15]:
            ev_idx += 1
            tm = r["發言時間"]
            ev_today.append({
                "序號": f"{d_iso}-{ev_idx:03d}",
                "日期": d_iso,
                "時間": f"{tm[:2]}:{tm[2:4]}",
                "代號": r["代號"],
                "公司": r["公司"],
                "追蹤": "否",
                "資本事件": "否",
                "類別": r["事件類別"],
                "主旨": r["主旨"],
            })

    cat_cnt: dict[str, int] = {}
    for r in news_rows:
        cat_cnt[r["事件類別"]] = cat_cnt.get(r["事件類別"], 0) + 1
    cats_today = [{"日期": d_iso, "類別": k, "則數": v} for k, v in sorted(cat_cnt.items(), key=lambda x: -x[1])]

    ins_today: list[dict[str, Any]] = []
    for j, x in enumerate(insider_alerts, 1):
        extra_bits = [x["grade"], x["method_type"]]
        if x.get("impact_days") is not None:
            extra_bits.append(f"衝擊{x['impact_days']}日量")
        if x.get("pledge_pct") is not None and x["pledge_pct"] >= 30:
            extra_bits.append(f"設質{x['pledge_pct']}%")
        if x.get("badge"):
            extra_bits.append(x["badge"])
        ins_today.append({
            "序號": f"{ins_iso}-{j}",
            "日期": ins_iso,
            "代號": x["code"],
            "公司": x["name"],
            "追蹤": "否",
            "身分": x["role"],
            "姓名": x["person"],
            "方式": "・".join(extra_bits),
            "股數": int(round(x["lots"] * 1000)) if x["lots"] else None,
        })

    bdir = os.path.join(data_dir, "board")
    if news_rows:
        ev_merged = merge_rolling_board(load_json_list(os.path.join(bdir, "events.json")), ev_today, d_iso)
        cats_merged = merge_rolling_board(load_json_list(os.path.join(bdir, "cats.json")), cats_today, d_iso)
        with open(os.path.join(bdir, "events.json"), "w", encoding="utf-8") as f:
            json.dump(ev_merged, f, ensure_ascii=False)
        with open(os.path.join(bdir, "cats.json"), "w", encoding="utf-8") as f:
            json.dump(cats_merged, f, ensure_ascii=False)
    if raw_ins_dates:
        ins_merged = merge_rolling_board(load_json_list(os.path.join(bdir, "insider.json")), ins_today, ins_iso)
        with open(os.path.join(bdir, "insider.json"), "w", encoding="utf-8") as f:
            json.dump(ins_merged, f, ensure_ascii=False)

    # 5) 輸出極精簡、供 Claude 排程與私人比對用的 radar_latest.json
    day_titles = [
        {
            "code": r["代號"],
            "name": r["公司"],
            "mkt": r["市場"],
            "time": f"{r['發言時間'][:2]}:{r['發言時間'][2:4]}",
            "cat": r["事件類別"],
            "more": r["其他命中"],
            "signal": r["訊號極性"],
            "noise": bool(r["雜訊過濾"]),
            "note": r["備註標籤"],
            "above20": True if r["站上20MA"] == "是" else (False if r["站上20MA"] == "否" else None),
            "chg_pct": float(r["最新漲跌%"]) if r["最新漲跌%"] else None,
            "badge": r["警示徽章"],
            "pledge_pct": float(r["董監設質%"]) if r["董監設質%"] else None,
            "subj": r["主旨"][:100],
        }
        for r in news_rows
    ]
    radar_latest = {
        "schema_version": "2.0",
        "updated_taipei": now_tp.strftime("%Y-%m-%d %H:%M"),
        "news_date": news_date,
        "insider_date": ins_date,
        "total_archive_days": len(files),
        "counts": {
            "total_news": len(news_rows),
            "noise_filtered": sum(1 for r in news_rows if r["雜訊過濾"]),
            "high_signal": sum(1 for r in news_rows if r["事件類別"] in HIGH_SIGNAL_CATS),
            "capital_events": sum(1 for r in news_rows if r["事件類別"] in CAPITAL_CATS),
            "self_eps": sum(1 for r in news_rows if r["事件類別"] == "自結獲利"),
            "capex_orders": sum(1 for r in news_rows if r["事件類別"] == "擴產與大單"),
            "risk_alerts": sum(1 for r in news_rows if r["事件類別"] == "風險警訊"),
            "insider_transfers": len(insider_alerts),
            "insider_grade_a": sum(1 for x in insider_alerts if x["grade"] == "A級"),
            "insider_non_transfers": sum(1 for r in ins_rows if r["類型"] == "未轉讓"),
        },
        "category_counts": cat_cnt,
        "fetch_errors": errors,
        "high_signal_highlights": [x for x in day_titles if x["cat"] in HIGH_SIGNAL_CATS][:60],
        "insider_alerts": insider_alerts,
        "day_titles": day_titles,
        "pledge_highlights": {
            "ym": pledge_data.get("ym"),
            "high_pledge_top": (pledge_data.get("high_pledge_top") or [])[:10],
            "insider_add_top": (pledge_data.get("insider_add_top") or [])[:10],
        },
    }
    with open(os.path.join(data_dir, "radar_latest.json"), "w", encoding="utf-8") as f:
        json.dump(radar_latest, f, ensure_ascii=False)

    print(json.dumps({
        "news_date": news_date,
        "insider_date": ins_date,
        "counts": radar_latest["counts"],
        "errors": errors,
        "archive_days": len(files),
    }, ensure_ascii=False))
    return radar_latest


def main() -> None:
    parser = argparse.ArgumentParser(description="台股重大訊息與內部人申報公開雷達引擎")
    parser.add_argument("--data-dir", default="data", help="輸出資料目錄")
    parser.add_argument("--skip-pledge", action="store_true", help="略過月度董監持股設質全市場下載")
    args = parser.parse_args()
    run_pipeline(args.data_dir, skip_pledge=args.skip_pledge)


if __name__ == "__main__":
    main()
