"""月線攻防（ma20_retest.py）全市場回測：多方＝回測月線後一根長紅站回、空方＝反彈月線後一根長黑跌回。

用法：
  python scripts/ma20_retest_backtest.py --fetch [--base URL]   # 先把全市場還原日K抓到 --dir（預設 ./ma20bt_bars，約 2,000 檔、幾分鐘）
  python scripts/ma20_retest_backtest.py                        # 只跑回測

做法（2026-12-18，近 3 年）：訊號日收盤後算條件，隔天開盤進場，抱 1／3／5／10 天（第 N 天收盤出），扣來回成本 0.3798%
（空方沒算借券費）；開盤漲（空方跌）停的進不了不算。「超額」＝跟同一天、同樣條件（近 20 日均成交值 3,000 萬以上、10 元以上）
全市場股票用同樣方式進出的平均比，t 值是「每天一個平均」的聚集 t（同一天的訊號不當獨立樣本）。前後半段＝訊號日期的中位數切兩半。
不連 FinMind、不用永豐；--fetch 只讀 Railway 的 /api/hub/bars1d（每檔一次、1 秒內回）。
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import statistics
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ma20_retest as M  # noqa: E402

COST = 0.3798       # 來回手續費＋證交稅（%）
LIMIT_GAP = 9.5     # 開盤離昨收 9.5% 以上＝漲停（空方＝跌停）開，進不了
HOLDS = (1, 3, 5, 10)
BASE = "https://hanstock-production-b872.up.railway.app"


def fetch_all(directory: str, base: str) -> None:
    os.makedirs(directory, exist_ok=True)
    with urllib.request.urlopen(f"{base}/api/hub/revenue-hunt", timeout=60) as r:   # 全市場代號清單（約 2,000 檔）
        codes = [row[0] for row in json.load(r)["rows"] if len(row[0]) == 4 and row[0].isdigit() and not row[0].startswith("00")]

    def one(code: str) -> None:
        path = os.path.join(directory, code + ".json")
        if os.path.exists(path):
            return
        with urllib.request.urlopen(f"{base}/api/hub/bars1d/{code}?limit=900&adjusted=1", timeout=60) as r:
            bars = json.load(r).get("bars", [])
        with open(path, "w") as f:
            json.dump([[b["ts"][:10], b["open"], b["high"], b["low"], b["close"], b["volume"]] for b in bars], f)

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(one, codes))


def load(directory: str) -> dict[str, tuple]:
    out = {}
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        bars = [b for b in json.load(open(os.path.join(directory, name))) if b[1] and b[2] and b[3] and b[4] and b[4] > 0 and b[1] > 0]
        if len(bars) >= 120:
            out[name[:-5]] = tuple(zip(*bars))   # dates, o, h, l, c, v
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--dir", default="ma20bt_bars")
    parser.add_argument("--base", default=BASE)
    args = parser.parse_args()
    if args.fetch:
        fetch_all(args.dir, args.base)
    data = load(args.dir)
    print("股票", len(data))
    base = collections.defaultdict(lambda: {n: [0.0, 0] for n in HOLDS})   # 日期 → 抱 N 天 → [報酬總和, 檔數]
    sigs: dict[str, list[tuple[str, int]]] = {"long": [], "short": []}
    for code, (dates, o, h, l, c, v) in data.items():
        n = len(c)
        ma20 = M.ma_series([float(x) for x in c], 20)
        o, h, l, c, v = ([float(x) for x in col] for col in (o, h, l, c, v))
        for i in range(60, n - 1):
            if not M.liquid(c, v, i):
                continue
            entry = o[i + 1]
            for hold in HOLDS:
                x = i + hold
                if x < n:
                    b = base[dates[i]][hold]
                    b[0] += c[x] / entry - 1
                    b[1] += 1
            f = M.features_at(o, h, l, c, v, ma20, i)
            if f is None:
                continue
            if M.long_hit(f) and entry < c[i] * (1 + LIMIT_GAP / 100):
                sigs["long"].append((code, i))
            if M.short_hit(f) and entry > c[i] * (1 - LIMIT_GAP / 100):
                sigs["short"].append((code, i))
    for side in ("long", "short"):
        print(f"== {'多：回測月線長紅站回' if side == 'long' else '空：反彈月線長黑跌回'}　訊號 {len(sigs[side])} 次")
        for hold in HOLDS:
            rets, exc, by_day, days = [], [], collections.defaultdict(list), []
            for code, i in sigs[side]:
                dates, o, h, l, c, v = data[code]
                x = i + hold
                if x >= len(c):
                    continue
                gross = float(c[x]) / float(o[i + 1]) - 1
                bs, bn = base[dates[i]][hold]
                avg = bs / bn if bn else 0.0
                sign = 1 if side == "long" else -1
                rets.append(sign * gross * 100 - COST)
                exc.append(sign * (gross - avg) * 100)
                by_day[dates[i]].append(exc[-1])
                days.append(dates[i])
            if len(rets) < 30:
                continue
            means = [statistics.mean(v) for v in by_day.values()]
            t = statistics.mean(means) / (statistics.stdev(means) / math.sqrt(len(means))) if len(means) > 2 and statistics.stdev(means) > 0 else 0.0
            mid = sorted(days)[len(days) // 2]
            h1 = [e for e, d in zip(exc, days) if d < mid]
            h2 = [e for e, d in zip(exc, days) if d >= mid]
            print(f"  抱 {hold:>2} 天　n={len(rets)}　平均 {statistics.mean(rets):+.2f}%　中位 {statistics.median(rets):+.2f}%　賺 {100 * sum(r > 0 for r in rets) / len(rets):.0f}%"
                  f"　超額 {statistics.mean(exc):+.2f}（t={t:+.1f}）　前半 {statistics.mean(h1):+.2f}｜後半 {statistics.mean(h2):+.2f}")


if __name__ == "__main__":
    main()
