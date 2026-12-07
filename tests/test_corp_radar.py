import csv
import json
import os
import re
import sys
import tempfile
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "claude_setup"))

import radar_engine  # noqa: E402
import apply_watchlist  # noqa: E402


class TestCorpRadarEngine(unittest.TestCase):
    def test_noise_filter_and_self_eps_rescue(self):
        # 1) 單純注意交易標準 + 說明提及可轉換公司債：必須降噪，且不可誤判為可轉債資本事件
        subj1 = "本公司有價證券近期多次達公布注意交易資訊標準，故公告相關訊息，以利投資人區別瞭解"
        desc1 = "依主管機關規定辦理。本公司前發行之可轉換公司債無異常。"
        cat1, more1, noise1, note1 = radar_engine.classify_news(subj1, desc1)
        self.assertTrue(noise1)
        self.assertEqual(cat1, "行政例行")
        self.assertNotIn("可轉債", more1)
        self.assertEqual(note1, "")

        # 2) 注意交易公告但含單月自結 EPS：不可降噪，且應萃取 EPS
        subj2 = "公告本公司有價證券達公布注意交易資訊標準，自結最近一月財務資訊"
        desc2 = "單月營業收入12億元，稅前淨利1.8億元，每股稅後盈餘為1.45元。"
        cat2, _, noise2, note2 = radar_engine.classify_news(subj2, desc2)
        self.assertFalse(noise2)
        self.assertEqual(cat2, "自結獲利")
        self.assertEqual(note2, "自結EPS 1.45元")

        # 3) 轉換價格調整為例行雜訊
        cat3, _, noise3, _ = radar_engine.classify_news("公告本公司國內第三次無擔保轉換公司債轉換價格調整", "")
        self.assertTrue(noise3)
        self.assertEqual(cat3, "行政例行")

    def test_expert_categories(self):
        cat_capex, _, noise_capex, _ = radar_engine.classify_news(
            "公告本公司董事會決議通過資本支出25億元新建廠房案", ""
        )
        self.assertFalse(noise_capex)
        self.assertEqual(cat_capex, "擴產與大單")

        cat_risk, _, noise_risk, _ = radar_engine.classify_news(
            "公告本公司財務主管暨會計主管辭任", ""
        )
        self.assertFalse(noise_risk)
        self.assertEqual(cat_risk, "風險警訊")

    def test_insider_grading(self):
        # 信託/贈與不論張數皆為 C級
        self.assertEqual(
            radar_engine.grade_insider_filing("信託／贈與", 3000.0, 4.2, 0.8, "董事長"),
            "C級",
        )
        # 一般交易高衝擊均量天數 >= 1.5 -> A級
        self.assertEqual(
            radar_engine.grade_insider_filing("一般交易", 400.0, 1.8, 0.1, "法人董事代表人"),
            "A級",
        )
        # 董事長一般交易 >= 200張 -> A級
        self.assertEqual(
            radar_engine.grade_insider_filing("一般交易", 250.0, 0.3, 0.05, "董事長本人"),
            "A級",
        )
        # 一般交易低張數、低衝擊 -> B級
        self.assertEqual(
            radar_engine.grade_insider_filing("一般交易", 20.0, 0.05, 0.002, "經理人"),
            "B級",
        )
        # 鉅額／盤後 < 1000張 -> C級；>= 1000張 -> B級
        self.assertEqual(
            radar_engine.grade_insider_filing("鉅額／盤後", 500.0, 2.0, 0.2, "大股東"),
            "C級",
        )
        self.assertEqual(
            radar_engine.grade_insider_filing("鉅額／盤後", 1200.0, 2.0, 0.2, "大股東"),
            "B級",
        )

    def test_merge_rolling_board_30_days_idempotent(self):
        old = [{"日期": f"2026-11-{d:02d}", "值": d} for d in range(1, 31)]
        # 同日重跑應覆寫而非疊加
        same_day = [{"日期": "2026-11-30", "值": 999}]
        merged1 = radar_engine.merge_rolling_board(old, same_day, "2026-11-30", keep_days=30)
        self.assertEqual(len([x for x in merged1 if x["日期"] == "2026-11-30"]), 1)
        self.assertEqual([x["值"] for x in merged1 if x["日期"] == "2026-11-30"][0], 999)
        self.assertEqual(len(merged1), 30)

        # 新的一天加入，最舊一天應被淘汰
        next_day = [{"日期": "2026-12-01", "值": 1000}]
        merged2 = radar_engine.merge_rolling_board(merged1, next_day, "2026-12-01", keep_days=30)
        dates2 = {x["日期"] for x in merged2}
        self.assertEqual(len(dates2), 30)
        self.assertNotIn("2026-11-01", dates2)
        self.assertIn("2026-12-01", dates2)

    def test_apply_watchlist_empty_and_populated(self):
        radar = {
            "schema_version": "2.0",
            "updated_taipei": "2026-12-07 08:00",
            "news_date": "20261204",
            "insider_date": "20261204",
            "total_archive_days": 5,
            "counts": {
                "total_news": 2,
                "noise_filtered": 0,
                "high_signal": 1,
                "capital_events": 0,
                "self_eps": 1,
                "capex_orders": 0,
                "risk_alerts": 0,
                "insider_transfers": 1,
                "insider_grade_a": 1,
                "insider_non_transfers": 0,
            },
            "high_signal_highlights": [
                {"code": "2330", "name": "台積電", "cat": "自結獲利", "note": "自結EPS 5.0元", "badge": "", "above20": True, "subj": "自結獲利"}
            ],
            "insider_alerts": [
                {"code": "2317", "name": "鴻海", "grade": "A級", "method_type": "一般交易", "role": "董事", "person": "測試", "lots": 500, "impact_days": 1.6, "capital_pct": 0.01, "pledge_pct": 10.0, "above20": False}
            ],
            "day_titles": [
                {"code": "2330", "name": "台積電", "time": "17:00", "cat": "法說會", "more": "", "noise": False, "note": "", "badge": "", "above20": True, "chg_pct": 1.2, "subj": "召開法人說明會"}
            ],
            "pledge_highlights": {"ym": "11510", "high_pledge_top": [], "insider_add_top": []},
        }
        events = [
            {"序號": "2026-12-04-001", "日期": "2026-12-04", "時間": "18:00", "代號": "2330", "公司": "台積電", "追蹤": "否", "資本事件": "否", "類別": "自結獲利", "主旨": "自結獲利"}
        ]
        cats = [{"日期": "2026-12-04", "類別": "自結獲利", "則數": 1}]
        insider = [
            {"序號": "2026-12-04-1", "日期": "2026-12-04", "代號": "2317", "公司": "鴻海", "追蹤": "否", "身分": "董事", "姓名": "測試", "方式": "A級・一般交易", "股數": 500000}
        ]

        # A. 空白名單測試
        with tempfile.TemporaryDirectory() as tmp:
            empty_csv = os.path.join(tmp, "watchlist.csv")
            with open(empty_csv, "w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerow(["代號", "公司", "來源"])
            wl_empty = apply_watchlist.load_watchlist(empty_csv)
            self.assertEqual(wl_empty, {})
            ev1, _, ins1 = apply_watchlist.apply_watchlist_to_boards(radar, events, cats, insider, wl_empty)
            self.assertTrue(all(r["追蹤"] == "否" for r in ev1))
            self.assertTrue(all(r["追蹤"] == "否" for r in ins1))
            md1, push1 = apply_watchlist.render_private_report(radar, wl_empty)
            self.assertIn("空白", md1)
            self.assertIn("追蹤命中 0 筆", push1)

        # B. 填入測試追蹤股（合成案例 2330 與 2317），應標記是並補齊法說會
        wl_pop = {"2330": "台積電", "2317": "鴻海"}
        ev2, _, ins2 = apply_watchlist.apply_watchlist_to_boards(radar, events, cats, insider, wl_pop)
        self.assertEqual(len(ev2), 2)
        self.assertTrue(all(r["追蹤"] == "是" for r in ev2))
        self.assertTrue(any(r["類別"] == "法說會" for r in ev2))
        self.assertEqual(ins2[0]["追蹤"], "是")
        md2, push2 = apply_watchlist.render_private_report(radar, wl_pop)
        self.assertIn("★ 2330 台積電", md2)
        self.assertIn("追蹤命中 2 筆", push2)

    def test_prev_board_merge_and_rewatch(self):
        radar = {"news_date": "20261206", "insider_date": "20261204", "day_titles": [], "counts": {}}
        prev_ev = [
            {"序號": "2026-12-03-001", "日期": "2026-12-03", "時間": "18:00", "代號": "2330", "公司": "台積電", "追蹤": "是", "資本事件": "否", "類別": "法說會", "主旨": "舊事件"}
        ]
        prev_cats = [{"日期": "2026-12-03", "類別": "法說會", "則數": 1}]
        prev_ins = [{"序號": "2026-12-03-1", "日期": "2026-12-03", "代號": "2330", "公司": "台積電", "追蹤": "是", "身分": "董事", "姓名": "測試", "方式": "B級", "股數": 1000}]
        new_ev = [
            {"序號": "2026-12-06-001", "日期": "2026-12-06", "時間": "12:00", "代號": "2881", "公司": "富邦金", "追蹤": "否", "資本事件": "否", "類別": "董監與經理人", "主旨": "董事會公告"}
        ]
        new_cats = [{"日期": "2026-12-06", "類別": "董監與經理人", "則數": 1}]
        new_ins = [{"序號": "2026-12-04-1", "日期": "2026-12-04", "代號": "2344", "公司": "華邦電", "追蹤": "否", "身分": "董事本人", "姓名": "測試", "方式": "A級", "股數": 30000000}]
        ev_out, cats_out, ins_out = apply_watchlist.apply_watchlist_to_boards(
            radar, new_ev, new_cats, new_ins, {},
            prev_events=prev_ev, prev_cats=prev_cats, prev_insider=prev_ins,
        )
        self.assertEqual({r["日期"] for r in ev_out}, {"2026-12-03", "2026-12-06"})
        self.assertEqual({r["日期"] for r in cats_out}, {"2026-12-03", "2026-12-06"})
        self.assertEqual({r["日期"] for r in ins_out}, {"2026-12-03", "2026-12-04"})
        # 空白名單下歷史舊列追蹤標記必須全數更新為「否」
        self.assertTrue(all(r["追蹤"] == "否" for r in ev_out))
        self.assertTrue(all(r["追蹤"] == "否" for r in ins_out))

    def test_fallback_events_when_no_high_signal(self):
        from unittest import mock

        sample_news = [
            {"出表日期": "1151206", "發言日期": "1151206", "發言時間": "120000", "公司代號": "2881", "公司名稱": "富邦金", "主旨 ": "公告本公司董事會決議事宜", "說明": "說明內容", "符合條款": "第51款", "事實發生日": "1151206"},
            {"出表日期": "1151206", "發言日期": "1151206", "發言時間": "110000", "公司代號": "2317", "公司名稱": "鴻海", "主旨 ": "代子公司公告取得理財型基金", "說明": "取得或處分有價證券", "符合條款": "第20款", "事實發生日": "1151206"},
        ]

        def fake_fetch(url, timeout=45, tries=3):
            if "t187ap04_L" in url:
                return sample_news
            return []

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(radar_engine, "fetch_json", side_effect=fake_fetch), \
                 mock.patch.object(radar_engine, "update_vol20_cache", return_value={}), \
                 mock.patch.object(radar_engine, "update_pledge_cache", return_value={"ym": None, "by_code": {}, "high_pledge_top": [], "insider_add_top": []}), \
                 mock.patch.object(radar_engine, "fetch_public_badges", return_value=(set(), set())):
                res = radar_engine.run_pipeline(tmp, skip_pledge=True)
            self.assertEqual(res["news_date"], "20261206")
            with open(os.path.join(tmp, "board", "events.json"), "r", encoding="utf-8") as f:
                ev = json.load(f)
            self.assertEqual(len(ev), 2)
            self.assertEqual(ev[0]["日期"], "2026-12-06")
            self.assertEqual(ev[0]["資本事件"], "否")

    def test_security_and_blank_watchlist_template(self):
        # 1) 驗證隨附範本 watchlist.csv 嚴格維持空白（只有標題列）
        tpl_path = os.path.join(ROOT_DIR, "claude_setup", "watchlist.csv")
        self.assertEqual(apply_watchlist.load_watchlist(tpl_path), {})

        # 2) 靜態檢查專案文字檔不含敏感金鑰或舊系統私人字眼
        secret_pat = re.compile(r"(AIza[0-9A-Za-z\-_]{20,}|ghp_[0-9A-Za-z]{20,}|sk-ant-[0-9A-Za-z\-_]+|CWA-[0-9A-Za-z\-]+|01a1951c-19c2-713d-b559-a2474e3ae2ba|WATCH_DEFAULT)")
        for dirpath, dirnames, filenames in os.walk(ROOT_DIR):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", ".venv")]
            for fn in filenames:
                if fn.endswith((".py", ".yml", ".yaml", ".md", ".csv", ".txt", ".json")):
                    fp = os.path.join(dirpath, fn)
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        text = f.read()
                    # 排除本測試檔自身的 regex 定義列
                    if os.path.abspath(fp) == os.path.abspath(__file__):
                        continue
                    self.assertIsNone(secret_pat.search(text), f"偵測到疑似敏感字串於 {fp}")


if __name__ == "__main__":
    unittest.main()
