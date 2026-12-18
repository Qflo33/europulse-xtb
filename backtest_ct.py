"""
EuroPulse XTB — test des règles court terme sur le passé (backtest)

On rejoue, jour par jour sur ~10 ans, les règles du classement court terme avec les cours de l'époque :
signal à la clôture, achat à l'ouverture suivante, sortie au niveau d'invalidation (cours - 2 x ATR)
ou après 15 séances, exactement comme le bilan en direct. Plusieurs variantes de règles sont comparées.

Limites (affichées sur le site) :
- l'univers est la liste d'actions d'aujourd'hui : les sociétés disparues ou sorties des indices
  manquent (biais du survivant), d'où la comparaison aussi avec la moyenne de ces mêmes actions ;
- les signaux se chevauchent dans le temps : les résultats ne sont pas indépendants ;
- frais estimés (spread) déduits, impôts non compris (PEA).

Résultat : history/backtest_ct.json (lu par le site).
"""
import json
import logging
import math
from datetime import datetime, timezone
from typing import Dict, Any, List

import numpy as np
import pandas as pd
import yfinance as yf

from daily_xtb_radar import (
    load_universe, sector_family, BENCHMARK_TICKER, REFERENCE_ETF_CANDIDATES, COST_ROUND_TRIP_PCT,
    CT_MIN_DAILY_VALUE_MEUR, CT_RSI_MIN, CT_RSI_MAX, CT_OVEREXTENDED_PERF5, CT_STOP_ATR_MULT,
    CT_MAX_SESSIONS, TOP_N, MAX_PRICE_PRIORITY_EUR,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("backtest")

OUT_PATH = "history/backtest_ct.json"
PERIOD = "11y"           # 10 ans testés + 1 an pour calculer les moyennes
WARMUP_BARS = 210

VARIANTS = [
    {"id": "actuelle_sans_secteur", "label": "Règles actuelles (avant ce changement)",
     "momentum": "court", "regime": False, "sectorCap": False},
    {"id": "actuelle", "label": "Règles actuelles + 1 valeur par secteur",
     "momentum": "court", "regime": False, "sectorCap": True},
    {"id": "actuelle_regime", "label": "Règles actuelles + 1 par secteur + marché haussier",
     "momentum": "court", "regime": True, "sectorCap": True},
    {"id": "long", "label": "Élan 3-6 mois + 1 par secteur",
     "momentum": "long", "regime": False, "sectorCap": True},
    {"id": "long_regime", "label": "Élan 3-6 mois + 1 par secteur + marché haussier",
     "momentum": "long", "regime": True, "sectorCap": True},
]


def download(symbols: List[str]) -> Dict[str, pd.DataFrame]:
    df = yf.download(symbols, period=PERIOD, interval="1d", group_by="ticker",
                     auto_adjust=False, threads=True, progress=False)
    out = {}
    for sym in symbols:
        try:
            sub = (df[sym] if len(symbols) > 1 else df).dropna(subset=["Close"])
        except KeyError:
            continue
        if len(sub) < WARMUP_BARS + 50:
            continue
        sub = sub.copy()
        # Cours ajustés des dividendes et divisions (comme le robot quotidien)
        adj = sub["Adj Close"] if "Adj Close" in sub.columns else sub["Close"]
        f = (adj / sub["Close"]).fillna(1.0)
        sub["RawClose"] = sub["Close"]
        for k in ("Open", "High", "Low", "Close"):
            sub[k] = sub[k] * f
        out[sym] = sub
    return out


def indicators(d: pd.DataFrame) -> pd.DataFrame:
    c = d["Close"]
    o = pd.DataFrame(index=d.index)
    o["c"] = c
    o["mm20"] = c.rolling(20).mean()
    o["mm50"] = c.rolling(50).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    o["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
    prev = c.shift(1)
    tr = pd.concat([d["High"] - d["Low"], (d["High"] - prev).abs(), (d["Low"] - prev).abs()], axis=1).max(axis=1)
    o["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    for n in (5, 20, 60, 120):
        o[f"p{n}"] = (c / c.shift(n) - 1) * 100
    o["value20"] = (d["RawClose"] * d["Volume"]).rolling(20).mean() / 1e6
    o["raw"] = d["RawClose"]
    return o


def run() -> None:
    universe = load_universe()
    metas = {m["ticker"]: m for m in universe}
    ref_syms = [t for t, _ in REFERENCE_ETF_CANDIDATES]
    data = download(list(metas) + [BENCHMARK_TICKER] + ref_syms)
    if BENCHMARK_TICKER not in data:
        raise RuntimeError("Euro Stoxx 50 indisponible")
    # Référence la plus ancienne disponible, pour couvrir toute la période testée
    avail = [(t, n) for t, n in REFERENCE_ETF_CANDIDATES if t in data]
    ref_sym, ref_name = max(avail, key=lambda tn: len(data[tn[0]])) if avail else (None, None)
    if not ref_sym:
        raise RuntimeError("Aucun ETF de référence disponible")
    log.info(f"{len([s for s in metas if s in data])} actions, référence {ref_sym}")

    bench = data[BENCHMARK_TICKER]
    cal = bench.index
    bc = bench["Close"]
    bperf = {n: (bc / bc.shift(n) - 1) * 100 for n in (20, 60, 120)}
    bull = bc > bc.rolling(200).mean()
    ref = data[ref_sym].reindex(cal).ffill()

    ind = {s: indicators(data[s]).reindex(cal) for s in metas if s in data}
    tickers = list(ind)
    # Indice « même univers, poids égaux » (clôture à clôture) pour neutraliser le biais du survivant
    rets = pd.DataFrame({s: data[s]["Close"].reindex(cal).pct_change(fill_method=None) for s in tickers})
    ew = (1 + rets.mean(axis=1).fillna(0)).cumprod()

    def field(name):
        return pd.DataFrame({s: ind[s][name] for s in tickers})

    F = {k: field(k) for k in ("c", "mm20", "mm50", "rsi", "atr", "p5", "p20", "p60", "p120", "value20", "raw")}
    rs = {n: F[f"p{n}"].sub(bperf[n], axis=0) for n in (20, 60, 120)}
    base = ((F["value20"] >= CT_MIN_DAILY_VALUE_MEUR) & F["mm20"].notna() & F["mm50"].notna() & F["atr"].notna()
            & (F["c"] > F["mm50"]) & (F["mm20"] > F["mm50"])
            & (F["rsi"] >= CT_RSI_MIN) & (F["rsi"] <= CT_RSI_MAX))
    overext = (F["p5"] - CT_OVEREXTENDED_PERF5).clip(lower=0).fillna(0)
    stops = F["c"] - CT_STOP_ATR_MULT * F["atr"]

    groups = {s: set(metas[s]["groups"]) for s in tickers}
    fam = {s: sector_family(metas[s]["sector"]) for s in tickers}
    views = {
        "all": lambda s, i: True,
        "cac40": lambda s, i: "CAC40" in groups[s],
        "estoxx50": lambda s, i: "ESTOXX50" in groups[s],
        "under50": lambda s, i: F["raw"].iat[i, tickers.index(s)] < MAX_PRICE_PRIORITY_EUR,
    }
    bars = {s: data[s] for s in tickers}
    bar_pos = {s: {ts: k for k, ts in enumerate(bars[s].index)} for s in tickers}

    def simulate(sym, sig_ts, stop):
        df = bars[sym]
        k = bar_pos[sym].get(sig_ts)
        if k is None or k + 1 >= len(df):
            return None
        entry_ts = df.index[k + 1]
        entry = float(df["Open"].iat[k + 1])
        if not entry > 0:
            return None
        sessions, exit_ts, exit_px, how = 0, None, None, None
        for j in range(k + 1, len(df)):
            o, lo, c = (float(df[x].iat[j]) for x in ("Open", "Low", "Close"))
            ts = df.index[j]
            if o <= stop:
                exit_ts, exit_px, how = ts, o, "stop_open"; break
            if lo <= stop:
                exit_ts, exit_px, how = ts, stop, "stop"; break
            sessions += 1
            if sessions >= CT_MAX_SESSIONS:
                exit_ts, exit_px, how = ts, c, "duree"; break
        if exit_ts is None:
            return None   # pas encore terminé
        exit_field = "Open" if how == "stop_open" else "Close"
        r_ref = None
        if entry_ts in ref.index and exit_ts in ref.index:
            r0, r1 = ref["Open"].get(entry_ts), ref[exit_field].get(exit_ts)
            if r0 and r1 and r0 == r0 and r1 == r1:
                r_ref = (r1 / r0 - 1) * 100
        prev_ts = cal[cal < entry_ts]
        r_ew = None
        if len(prev_ts) and exit_ts in ew.index:
            r_ew = (ew[exit_ts] / ew[prev_ts[-1]] - 1) * 100
        return {"entry": entry_ts, "exit": exit_ts, "ret": (exit_px / entry - 1) * 100 - COST_ROUND_TRIP_PCT,
                "ref": r_ref, "ew": r_ew, "sessions": sessions, "how": how}

    results = []
    start_i = WARMUP_BARS
    for v in VARIANTS:
        if v["momentum"] == "court":
            ok = base & (rs[20] > 0)
            score = rs[20] + 0.5 * rs[60].fillna(0) - overext
        else:
            ok = base & (rs[60] > 0)
            score = rs[60] + 0.5 * rs[120].fillna(0) - overext
        ok = ok & score.notna()
        active_until: Dict[str, pd.Timestamp] = {}
        trades = []
        n_days_signal = 0
        for i in range(start_i, len(cal) - 1):
            ts = cal[i]
            if v["regime"] and not bool(bull.iat[i]):
                continue
            row_ok = ok.iloc[i]
            cands = [s for s in tickers if bool(row_ok.get(s, False))]
            if not cands:
                continue
            sc = score.iloc[i]
            cands.sort(key=lambda s: sc[s], reverse=True)
            chosen = set()
            for vname, belongs in views.items():
                fams, top = set(), []
                for s in cands:
                    if not belongs(s, i):
                        continue
                    if v["sectorCap"] and fam[s] in fams:
                        continue
                    top.append(s); fams.add(fam[s])
                    if len(top) == TOP_N:
                        break
                chosen.update(top)
            if chosen:
                n_days_signal += 1
            for s in chosen:
                if s in active_until and active_until[s] >= ts:
                    continue
                t = simulate(s, ts, float(stops.iat[i, tickers.index(s)]))
                if t is None:
                    active_until[s] = cal[-1]
                    continue
                active_until[s] = t["exit"]
                t.update(ticker=s, signal=ts)
                trades.append(t)
        results.append((v, trades, n_days_signal))
        log.info(f"{v['id']} : {len(trades)} signaux")

    def summarize(trades):
        if not trades:
            return {"count": 0}
        r = np.array([t["ret"] for t in trades])
        pairs = [(t["ret"], t["ref"]) for t in trades if t["ref"] is not None]
        ew_pairs = [(t["ret"], t["ew"]) for t in trades if t["ew"] is not None]
        ex = np.array([a - b for a, b in pairs]) if pairs else np.array([])
        out = {
            "count": len(trades),
            "avgReturn": round(float(r.mean()), 2),
            "medianReturn": round(float(np.median(r)), 2),
            "winRate": round(float((r > 0).mean() * 100), 1),
            "avgRef": round(float(np.mean([b for _, b in pairs])), 2) if pairs else None,
            "avgExcess": round(float(ex.mean()), 2) if len(ex) else None,
            "beatRate": round(float((ex > 0).mean() * 100), 1) if len(ex) else None,
            "avgExcessEW": round(float(np.mean([a - b for a, b in ew_pairs])), 2) if ew_pairs else None,
            "stopRate": round(100 * sum(t["how"] != "duree" for t in trades) / len(trades), 1),
            "avgSessions": round(float(np.mean([t["sessions"] for t in trades])), 1),
            "best": round(float(r.max()), 1), "worst": round(float(r.min()), 1),
        }
        # Indicateur de solidité : écart moyen / erreur type (les signaux se chevauchent : à prendre avec prudence)
        if len(ex) > 2 and ex.std() > 0:
            out["tStat"] = round(float(ex.mean() / (ex.std(ddof=1) / math.sqrt(len(ex)))), 2)
        return out

    payload_variants = []
    for v, trades, n_days in results:
        by_year = {}
        for t in trades:
            by_year.setdefault(str(t["entry"].year), []).append(t)
        years = []
        for y in sorted(by_year):
            sm = summarize(by_year[y])
            years.append({"year": y, "count": sm["count"], "avgReturn": sm["avgReturn"],
                          "avgExcess": sm.get("avgExcess"), "beatRate": sm.get("beatRate"),
                          "avgExcessEW": sm.get("avgExcessEW")})
        payload_variants.append({**v, **summarize(trades), "byYear": years,
                                 "yearsPositive": sum(1 for y in years if (y["avgExcess"] or 0) > 0),
                                 "yearsPositiveEW": sum(1 for y in years if (y["avgExcessEW"] or 0) > 0),
                                 "yearsTotal": len(years)})

    first = cal[start_i].date().isoformat()
    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "periodStart": first, "periodEnd": cal[-1].date().isoformat(),
        "universeTested": len(tickers),
        "reference": {"ticker": ref_sym, "name": ref_name},
        "costRoundTripPct": COST_ROUND_TRIP_PCT,
        "rules": {"rsiMin": CT_RSI_MIN, "rsiMax": CT_RSI_MAX, "stopAtrMult": CT_STOP_ATR_MULT,
                  "maxSessions": CT_MAX_SESSIONS, "minDailyValueMEUR": CT_MIN_DAILY_VALUE_MEUR},
        "variants": payload_variants,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    for pv in payload_variants:
        log.info(f"{pv['id']:24s} n={pv['count']:5d} moy={pv.get('avgReturn')} ref={pv.get('avgRef')} "
                 f"écart={pv.get('avgExcess')} t={pv.get('tStat')} vsEW={pv.get('avgExcessEW')} "
                 f"années+={pv['yearsPositive']}/{pv['yearsTotal']}")


if __name__ == "__main__":
    run()
