"""
EuroPulse XTB — mise à jour quotidienne de data.json

Principes (étape 1 « données fiables ») :
- Aucun chiffre inventé : si une donnée manque, elle vaut None et le site affiche « N/C ».
- Les signaux (mieux notées / à surveiller) sont calculés par le code, de façon transparente.
- L'IA (Gemini) n'écrit que des explications à partir des chiffres et des titres fournis ;
  elle ne choisit pas les signaux et ne fournit aucun chiffre.
"""
import os
import csv
import json
import time
import math
import logging
from datetime import datetime, timezone, date
from typing import List, Dict, Any, Optional

import yfinance as yf
import feedparser

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("EuroPulseXTB")

OUTPUT_JSON_PATH = "data.json"
MAX_PRICE_PRIORITY_EUR = 50.0

# Règles de sélection (affichées aussi sur le site, pour que tout soit vérifiable)
MIN_ANALYSTS_FOR_RANKING = 5      # en dessous, le consensus est jugé trop mince
FULL_CONFIDENCE_ANALYSTS = 10     # à partir de là, le potentiel compte à 100 %
BUY_MAX_RECO_MEAN = 2.5           # échelle Yahoo : 1 = achat fort … 5 = vente
AVOID_MIN_RECO_MEAN = 3.0         # consensus « conserver » ou pire
SUSPECT_UPSIDE_MAX = 50.0         # potentiel > +50 % : très rare sur une grande valeur, à vérifier
SUSPECT_UPSIDE_MIN = -60.0
TOP_N = 3

# Moyen terme : prise en compte de l'évolution de l'objectif moyen des analystes
REVISION_MIN_DAYS, REVISION_TARGET_DAYS, REVISION_MAX_DAYS = 20, 30, 45
REVISION_CAP = 10.0               # bonus/malus plafonné à ±10 points

# Court terme (2 à 15 séances) : règles de tendance et d'élan
BENCHMARK_TICKER = "^STOXX50E"    # Euro Stoxx 50, référence de comparaison
CT_MIN_DAILY_VALUE_MEUR = 1.0     # au moins 1 M€ échangé par jour en moyenne (liquidité)
CT_RSI_MIN, CT_RSI_MAX = 50.0, 70.0
CT_OVEREXTENDED_PERF5 = 8.0       # au-delà de +8 % en 5 séances, la hausse est jugée trop étirée
CT_STOP_ATR_MULT = 2.0            # niveau d'invalidation = cours - 2 x ATR(14)
CT_MAX_SESSIONS = 15
HISTORY_PATH = "history/daily.csv"
TRADES_PATH = "history/trades.csv"
MT_MAX_SESSIONS = 252             # un signal moyen terme est clos au plus tard après ~1 an
MIN_TRADES_FOR_CONFIDENCE = 30    # en dessous, les statistiques du bilan sont jugées peu fiables
TRADE_FIELDS = ["id", "horizon", "ticker", "name", "views", "signalDate", "stop", "status",
                "entryDate", "entryPrice", "benchEntry", "exitSignalDate", "exitDate", "exitPrice",
                "exitReason", "sessions", "lastDate", "lastPrice", "benchLast"]
HISTORY_FIELDS = ["date", "ticker", "price", "targetMean", "targetLow", "targetHigh", "analystCount",
                  "recommendationMean", "mtScore", "ctScore", "mtRankAll", "ctRankAll", "signalType", "ctSignalType"]

# Suffixes Yahoo -> suffixes utilisés dans l'application XTB (à confirmer dans l'app)
YAHOO_TO_XTB_SUFFIX = {
    ".PA": ".FR", ".AS": ".NL", ".DE": ".DE", ".MC": ".ES",
    ".MI": ".IT", ".BR": ".BE", ".LS": ".PT", ".HE": ".FI",
}

UNIVERSE_CSV_PATH = "universe.csv"
GROUP_LABELS = {
    "CAC40": "CAC 40",
    "ESTOXX50": "Euro Stoxx 50",
    "MIDCAP_FR": "Valeur moyenne française",
    "ZONE_EURO_SEL": "Sélection zone euro",
}
# Vues du site : chaque vue a son propre Top 3 et sa propre liste « à surveiller »
VIEWS = {
    "under50": lambda s: s["price"] < MAX_PRICE_PRIORITY_EUR,
    "cac40": lambda s: "CAC40" in s["groups"],
    "estoxx50": lambda s: "ESTOXX50" in s["groups"],
    "all": lambda s: True,
}
MAX_AI_EXPLAINED = 45  # l'IA ne commente que les valeurs qui apparaissent dans un classement


def load_universe(path: str = UNIVERSE_CSV_PATH) -> List[Dict[str, Any]]:
    """Lit universe.csv (une ligne par action, modifiable à la main sur GitHub)."""
    out, seen = [], set()
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            yahoo = (row.get("yahoo") or "").strip()
            if not yahoo or yahoo.startswith("#") or yahoo in seen:
                continue
            seen.add(yahoo)
            out.append({
                "id": yahoo.lower().replace(".", "-"),
                "ticker": yahoo,
                "xtbCode": (row.get("code_xtb") or "").strip() or None,
                "name": row["nom"].strip(),
                "country": row["pays"].strip(),
                "sector": row["secteur"].strip(),
                "groups": [g for g in (row.get("groupes") or "").split("|") if g],
                "peaEligible": (row.get("eligible_pea") or "").strip().lower(),
                "fractionalXTB": (row.get("fractionnable_xtb") or "").strip().lower(),
                "verifiedInXTB": (row.get("verifie_dans_xtb") or "").strip().lower() == "oui",
            })
    return out


RSS_FEEDS = [
    ("Les Échos - Bourse", "https://syndication.lesechos.fr/rss/rss_bourse.xml"),
    ("BFM Bourse", "https://www.tradingsat.com/rssbourse.xml"),
    ("Zonebourse", "https://www.zonebourse.com/rss/FeedNews.php"),
    ("Investing.com France", "https://fr.investing.com/rss/news.rss"),
]


# ==============================================================================
# Utilitaires
# ==============================================================================
def num(value: Any) -> Optional[float]:
    """Convertit en float, ou None si absent / invalide / NaN."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def xtb_code(ticker: str) -> str:
    for ysuf, xsuf in YAHOO_TO_XTB_SUFFIX.items():
        if ticker.endswith(ysuf):
            return ticker[: -len(ysuf)] + xsuf
    return ticker


def pct(a: float, b: float) -> float:
    return (a - b) / b * 100.0


# ==============================================================================
# 1. Données de marché et consensus (Yahoo Finance)
# ==============================================================================
def read_ratings_breakdown(tk: "yf.Ticker") -> Optional[Dict[str, int]]:
    """Vraie répartition des avis du mois en cours (période '0m'), sinon None."""
    try:
        rec = tk.recommendations
        if rec is None or rec.empty or "period" not in rec.columns:
            return None
        row = rec[rec["period"] == "0m"]
        if row.empty:
            return None
        r = row.iloc[0]
        buy = int((num(r.get("strongBuy")) or 0) + (num(r.get("buy")) or 0))
        hold = int(num(r.get("hold")) or 0)
        sell = int((num(r.get("sell")) or 0) + (num(r.get("strongSell")) or 0))
        return {"buy": buy, "hold": hold, "sell": sell} if buy + hold + sell > 0 else None
    except Exception as e:
        logger.info(f"Répartition des avis indisponible : {e}")
        return None


def dividend_yield_pct(info: Dict[str, Any], price: float, warnings: List[str]) -> Optional[float]:
    """
    Rendement en %. On confronte trois mesures publiées par Yahoo :
    - dividende annuel prévu (dividendRate) / cours ;
    - dividendYield (exprimé en % depuis 2025) ;
    - dividendes versés sur 12 mois (trailingAnnualDividendRate) / cours.
    On retient la plus prudente (la plus basse) et on signale les écarts importants.
    """
    candidates = []
    rate = num(info.get("dividendRate"))
    if rate and rate > 0 and price > 0:
        candidates.append(rate / price * 100.0)
    raw = num(info.get("dividendYield"))
    if raw and raw > 0:
        candidates.append(raw)
    trailing = num(info.get("trailingAnnualDividendRate"))
    if trailing and trailing > 0 and price > 0:
        candidates.append(trailing / price * 100.0)
    candidates = [c for c in candidates if c <= 20]  # au-delà, donnée presque sûrement fausse
    if not candidates:
        return None
    low, high = min(candidates), max(candidates)
    if high > low * 1.3:
        warnings.append(f"Rendement du dividende incertain ({low:.1f} % à {high:.1f} % selon la mesure)".replace(".", ","))
    elif low > 9:
        warnings.append(f"Rendement du dividende très élevé ({low:.1f} %) : à vérifier".replace(".", ","))
    return round(low, 2)


def download_histories(symbols: List[str]) -> Dict[str, Any]:
    """Télécharge en une fois 6 mois de cours (ouverture, plus haut, plus bas, clôture, volume)."""
    out = {}
    try:
        df = yf.download(symbols, period="6mo", interval="1d", group_by="ticker",
                         auto_adjust=True, threads=True, progress=False)
        for sym in symbols:
            try:
                sub = (df[sym] if len(symbols) > 1 else df).dropna(subset=["Close"])
                if len(sub) >= 25:
                    out[sym] = sub
            except KeyError:
                pass
    except Exception as e:
        logger.warning(f"Téléchargement groupé impossible ({e}) : passage action par action.")
    return out


def get_info_with_retry(tk: "yf.Ticker", symbol: str, tries: int = 3) -> Dict[str, Any]:
    for attempt in range(tries):
        try:
            return tk.info or {}
        except Exception as e:
            wait = 3 * (attempt + 1)
            logger.warning(f"Infos indisponibles pour {symbol} ({e}), nouvel essai dans {wait}s")
            time.sleep(wait)
    return {}


def technicals(df) -> Dict[str, Optional[float]]:
    """Indicateurs de tendance et d'élan calculés sur les cours quotidiens."""
    c = df["Close"].astype(float)
    price = float(c.iloc[-1])

    def perf(n):
        return pct(price, float(c.iloc[-(n + 1)])) if len(c) > n else None

    mm20 = float(c.tail(20).mean()) if len(c) >= 20 else None
    mm50 = float(c.tail(50).mean()) if len(c) >= 50 else None
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = float(100 - 100 / (1 + gain.iloc[-1] / loss.iloc[-1])) if loss.iloc[-1] > 0 else 100.0
    atr = None
    if {"High", "Low"} <= set(df.columns):
        prev_c = c.shift(1)
        tr = (df["High"] - df["Low"]).combine((df["High"] - prev_c).abs(), max).combine((df["Low"] - prev_c).abs(), max)
        atr = float(tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1])
    value20 = None
    if "Volume" in df.columns:
        v = (c * df["Volume"].astype(float)).tail(20).mean()
        value20 = float(v) / 1e6 if v == v else None
    return {"price": price, "mm20": mm20, "mm50": mm50, "rsi14": rsi, "atr14": atr,
            "perf5": perf(5), "perf20": perf(20), "perf60": perf(60), "dailyValueMEUR": value20}


def fetch_stock_market_data(meta: Dict[str, Any], hist=None) -> Optional[Dict[str, Any]]:
    symbol = meta["ticker"]
    warnings: List[str] = []
    try:
        tk = yf.Ticker(symbol)
        if hist is None:
            hist = tk.history(period="6mo", interval="1d")
        if hist is None or len(hist) < 25:
            logger.warning(f"Historique insuffisant pour {symbol}")
            return None
        closes = hist["Close"].dropna()
        tech = technicals(hist)

        price = float(closes.iloc[-1])
        prev = float(closes.iloc[-2])

        def back(n: int) -> float:
            return float(closes.iloc[-(n + 1)]) if len(closes) > n else float(closes.iloc[0])

        perf_1m, perf_3m, perf_6m = pct(price, back(21)), pct(price, back(63)), pct(price, float(closes.iloc[0]))

        # Volatilité annualisée sur 6 mois -> profil de risque factuel
        rets = closes.pct_change().dropna()
        vol = float(rets.std() * math.sqrt(252) * 100.0) if len(rets) > 10 else None
        if vol is None:
            risk_level = None
        elif vol < 20:
            risk_level = "Tranquille"
        elif vol < 35:
            risk_level = "Équilibré"
        else:
            risk_level = "Dynamique"

        info = get_info_with_retry(tk, symbol)
        currency = info.get("currency")
        if currency and currency != "EUR":
            warnings.append(f"Cotation en {currency}, pas en euros")

        n_analysts = info.get("numberOfAnalystOpinions")
        n_analysts = int(n_analysts) if num(n_analysts) else None
        t_mean = num(info.get("targetMeanPrice"))
        t_low = num(info.get("targetLowPrice"))
        t_high = num(info.get("targetHighPrice"))
        reco_mean = num(info.get("recommendationMean"))

        upside = upside_low = upside_high = None
        suspect = False
        if t_mean and t_mean > 0:
            upside = pct(t_mean, price)
            upside_low = pct(t_low, price) if t_low else None
            upside_high = pct(t_high, price) if t_high else None
            if upside > SUSPECT_UPSIDE_MAX or upside < SUSPECT_UPSIDE_MIN:
                suspect = True
                warnings.append(f"Objectif moyen à {upside:+.0f} % du cours : écart inhabituel, à vérifier")
        else:
            warnings.append("Pas d'objectif de cours des analystes disponible")

        if n_analysts is not None and n_analysts < MIN_ANALYSTS_FOR_RANKING:
            warnings.append(f"Seulement {n_analysts} analyste(s) : consensus peu représentatif")

        # Courbe mensuelle sur 6 mois pour le graphique
        months_fr = ["Jan", "Fév", "Mars", "Avr", "Mai", "Juin", "Juil", "Août", "Sept", "Oct", "Nov", "Déc"]
        monthly = closes.resample("ME").last().tail(6)
        history_6m = [{"month": months_fr[d.month - 1], "price": round(float(v), 2)} for d, v in monthly.items()]

        categories = [g.lower() for g in meta["groups"]]
        if price < MAX_PRICE_PRIORITY_EUR:
            categories.append("under50")

        r1 = lambda x: round(x, 1) if x is not None else None
        r2 = lambda x: round(x, 2) if x is not None else None
        return {
            **meta,
            "xtbCode": meta.get("xtbCode") or xtb_code(symbol),
            "groupLabels": [GROUP_LABELS.get(g, g) for g in meta["groups"]],
            "category": categories,
            "currency": currency or "EUR",
            "price": round(price, 2),
            "changeDay": round(pct(price, prev), 2),
            "perf1M": r1(perf_1m),
            "perf3M": r1(perf_3m),
            "perf6M": r1(perf_6m),
            "volatility": r1(vol),
            "riskLevel": risk_level,
            "targetPrice": r2(t_mean),
            "targetLow": r2(t_low),
            "targetHigh": r2(t_high),
            "upside": r1(upside),
            "upsideLow": r1(upside_low),
            "upsideHigh": r1(upside_high),
            "analystCount": n_analysts,
            "recommendationMean": r2(reco_mean),
            "ratingsBreakdown": read_ratings_breakdown(tk),
            "analystSource": "Consensus publié par Yahoo Finance",
            "dividendYieldPct": dividend_yield_pct(info, price, warnings),
            "isSuspect": suspect,
            "dataWarnings": warnings,
            "history6M": history_6m,
            "rawHeadlines": [],
            "mm20": r2(tech["mm20"]), "mm50": r2(tech["mm50"]), "rsi14": r1(tech["rsi14"]),
            "atr14": r2(tech["atr14"]), "perf5": r1(tech["perf5"]), "perf20": r1(tech["perf20"]),
            "perf60": r1(tech["perf60"]), "dailyValueMEUR": r1(tech["dailyValueMEUR"]),
        }
    except Exception as e:
        logger.error(f"Erreur de récupération pour {symbol} : {e}")
        return None


# ==============================================================================
# 2. Signaux calculés par le code (règles transparentes)
# ==============================================================================
def analyst_score(s: Dict[str, Any]) -> float:
    """Potentiel moyen des analystes, réduit quand peu d'analystes suivent la valeur."""
    confidence = min(1.0, (s["analystCount"] or 0) / FULL_CONFIDENCE_ANALYSTS)
    return s["upside"] * confidence


def rankable(s: Dict[str, Any]) -> bool:
    return (
        s["upside"] is not None
        and not s["isSuspect"]
        and (s["analystCount"] or 0) >= MIN_ANALYSTS_FOR_RANKING
    )


def is_buy_candidate(s: Dict[str, Any]) -> bool:
    return (
        rankable(s) and s["upside"] > 0
        and (s["recommendationMean"] is None or s["recommendationMean"] <= BUY_MAX_RECO_MEAN)
    )


def is_avoid_candidate(s: Dict[str, Any]) -> bool:
    return rankable(s) and (s["upside"] < 0 or (s["recommendationMean"] or 0) >= AVOID_MIN_RECO_MEAN)


# ---------- Historique quotidien (sert aux révisions d'objectifs et, plus tard, au bilan)
def load_history(path: str = HISTORY_PATH) -> List[Dict[str, str]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save_history(rows: List[Dict[str, str]], stocks: List[Dict[str, Any]], today: date,
                 path: str = HISTORY_PATH) -> None:
    """Ajoute l'instantané du jour (en remplaçant celui du même jour si le robot tourne deux fois)."""
    iso = today.isoformat()
    kept = [r for r in rows if r.get("date") != iso]
    for s in stocks:
        kept.append({
            "date": iso, "ticker": s["ticker"], "price": s["price"], "targetMean": s["targetPrice"],
            "targetLow": s["targetLow"], "targetHigh": s["targetHigh"], "analystCount": s["analystCount"],
            "recommendationMean": s["recommendationMean"], "mtScore": s.get("mtScore"), "ctScore": s.get("ctScore"),
            "mtRankAll": ((s["ranks"]["mt"].get("all") or {}).get("rank") if s["ranks"]["mt"].get("all", {}).get("type") == "buy" else None),
            "ctRankAll": ((s["ranks"]["ct"].get("all") or {}).get("rank") if s["ranks"]["ct"].get("all", {}).get("type") == "buy" else None),
            "signalType": s["signalType"], "ctSignalType": s["ctSignalType"],
        })
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        w.writeheader()
        for r in kept:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in HISTORY_FIELDS})


def add_target_revisions(stocks: List[Dict[str, Any]], rows: List[Dict[str, str]], today: date) -> None:
    """Évolution de l'objectif moyen des analystes depuis environ 30 jours (si l'historique le permet)."""
    by_ticker: Dict[str, List[tuple]] = {}
    for r in rows:
        t = num(r.get("targetMean"))
        try:
            d = date.fromisoformat(r["date"])
        except (KeyError, ValueError):
            continue
        if t:
            by_ticker.setdefault(r["ticker"], []).append((d, t))
    for s in stocks:
        s["targetRevision30d"] = s["targetRevisionDays"] = None
        if not s["targetPrice"]:
            continue
        candidates = [(abs((today - d).days - REVISION_TARGET_DAYS), d, t) for d, t in by_ticker.get(s["ticker"], [])
                      if REVISION_MIN_DAYS <= (today - d).days <= REVISION_MAX_DAYS]
        if candidates:
            _, d, t = min(candidates)
            s["targetRevision30d"] = round(pct(s["targetPrice"], t), 1)
            s["targetRevisionDays"] = (today - d).days


def mt_score(s: Dict[str, Any]) -> float:
    rev = s.get("targetRevision30d")
    bonus = max(-REVISION_CAP, min(REVISION_CAP, rev)) if rev is not None else 0.0
    return analyst_score(s) + bonus


# ---------- Court terme
def relative(perf: Optional[float], bench: Optional[float]) -> Optional[float]:
    return None if perf is None or bench is None else perf - bench


def ct_ready(s: Dict[str, Any]) -> bool:
    return (
        s["mm20"] is not None and s["mm50"] is not None and s["rs20"] is not None
        and (s["dailyValueMEUR"] or 0) >= CT_MIN_DAILY_VALUE_MEUR
    )


def is_ct_candidate(s: Dict[str, Any]) -> bool:
    return (
        ct_ready(s)
        and s["price"] > s["mm50"] and s["mm20"] > s["mm50"]          # tendance haussière
        and CT_RSI_MIN <= (s["rsi14"] or 0) <= CT_RSI_MAX              # élan, sans excès
        and s["rs20"] > 0                                               # fait mieux que l'Euro Stoxx 50
    )


def is_ct_avoid(s: Dict[str, Any]) -> bool:
    return ct_ready(s) and s["price"] < s["mm50"] and s["mm20"] < s["mm50"] and s["rs20"] < 0


def ct_score(s: Dict[str, Any]) -> float:
    score = s["rs20"] + 0.5 * (s["rs60"] or 0)
    if (s["perf5"] or 0) > CT_OVEREXTENDED_PERF5:
        score -= (s["perf5"] - CT_OVEREXTENDED_PERF5)
    return score


def add_short_term_fields(stocks: List[Dict[str, Any]], bench: Dict[str, Optional[float]]) -> None:
    for s in stocks:
        s["rs20"] = None if relative(s["perf20"], bench.get("perf20")) is None else round(relative(s["perf20"], bench.get("perf20")), 1)
        s["rs60"] = None if relative(s["perf60"], bench.get("perf60")) is None else round(relative(s["perf60"], bench.get("perf60")), 1)
        if s["mm20"] is None or s["mm50"] is None:
            s["trend"] = None
        elif s["price"] > s["mm50"] and s["mm20"] > s["mm50"]:
            s["trend"] = "haussière"
        elif s["price"] < s["mm50"] and s["mm20"] < s["mm50"]:
            s["trend"] = "baissière"
        else:
            s["trend"] = "hésitante"
        if s["atr14"]:
            stop = s["price"] - CT_STOP_ATR_MULT * s["atr14"]
            s["ctStop"] = round(stop, 2)
            s["ctStopPct"] = round(pct(stop, s["price"]), 1)
        else:
            s["ctStop"] = s["ctStopPct"] = None


def rank_views(stocks, buy_test, avoid_test, buy_key, avoid_key) -> Dict[str, Dict[str, Dict[str, Any]]]:
    ranks: Dict[str, Dict[str, Dict[str, Any]]] = {s["id"]: {} for s in stocks}
    for view, belongs in VIEWS.items():
        members = [s for s in stocks if belongs(s)]
        buys = sorted([s for s in members if buy_test(s)], key=buy_key, reverse=True)[:TOP_N]
        avoids = sorted([s for s in members if avoid_test(s) and s not in buys], key=avoid_key)[:TOP_N]
        for i, s in enumerate(buys):
            ranks[s["id"]][view] = {"type": "buy", "rank": i + 1}
        for i, s in enumerate(avoids):
            ranks[s["id"]][view] = {"type": "sell", "rank": i + 1}
    return ranks


def carry_since(prev: Dict[str, Any], key_sig: str, key_since: str, sig: str, today: date):
    since = prev.get(key_since) if prev.get(key_sig) == sig else None
    try:
        since_d = date.fromisoformat(since) if since else today
    except ValueError:
        since_d = today
    if sig == "neutral":
        return None, 0
    return since_d.isoformat(), (today - since_d).days


def compute_signals(stocks: List[Dict[str, Any]], previous: Optional[Dict[str, Any]], today: date) -> None:
    """
    Deux horizons, chacun avec un Top 3 et une liste « à surveiller » par vue :
    - moyen terme (6-12 mois) : potentiel des analystes pondéré + évolution de leur objectif sur ~30 jours ;
    - court terme (2-15 séances) : tendance, élan et force relative face à l'Euro Stoxx 50.
    """
    for s in stocks:
        s["mtScore"] = round(mt_score(s), 1) if rankable(s) else None
        s["analystScore"] = s["mtScore"]  # compatibilité avec le tri du tableau
        s["ctScore"] = round(ct_score(s), 1) if ct_ready(s) else None

    mt = rank_views(stocks, is_buy_candidate, is_avoid_candidate, mt_score, lambda s: s["upside"])
    ct = rank_views(stocks, is_ct_candidate, is_ct_avoid, ct_score, lambda s: s["rs20"])

    prev_by_id = {}
    if previous and isinstance(previous.get("stocks"), list):
        prev_by_id = {p.get("id"): p for p in previous["stocks"]}

    for s in stocks:
        s["ranks"] = {"mt": mt[s["id"]], "ct": ct[s["id"]]}
        if any(r["type"] == "buy" for r in mt[s["id"]].values()):
            sig = "buy"
        elif is_avoid_candidate(s):
            sig = "sell"
        else:
            sig = "neutral"
        if any(r["type"] == "buy" for r in ct[s["id"]].values()):
            ct_sig = "buy"
        elif is_ct_avoid(s):
            ct_sig = "sell"
        else:
            ct_sig = "neutral"
        s["signalType"], s["ctSignalType"] = sig, ct_sig
        s["topRank"] = (mt[s["id"]].get("all") or {}).get("rank")
        prev = prev_by_id.get(s["id"], {})
        s["signalSince"], s["streakDays"] = carry_since(prev, "signalType", "signalSince", sig, today)
        s["ctSince"], s["ctStreakDays"] = carry_since(prev, "ctSignalType", "ctSince", ct_sig, today)


def select_for_ai(stocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Valeurs à faire commenter par l'IA : celles qui apparaissent dans un classement (moyen ou court terme)."""
    ranked = [s for s in stocks if s["ranks"]["mt"] or s["ranks"]["ct"]]
    ranked.sort(key=lambda s: min([r["rank"] for h in ("mt", "ct") for r in s["ranks"][h].values()] or [9]))
    return ranked[:MAX_AI_EXPLAINED]


def fetch_company_headlines(stocks: List[Dict[str, Any]]) -> None:
    for s in stocks:
        try:
            items = yf.Ticker(s["ticker"]).news or []
        except Exception:
            items = []
        titles = []
        for item in items[:4]:
            content = item.get("content", item) if isinstance(item, dict) else {}
            title = content.get("title") or (item.get("title") if isinstance(item, dict) else None)
            if title:
                titles.append(title)
        s["rawHeadlines"] = titles
        time.sleep(0.2)


def fr(x: float) -> str:
    return f"{x:.2f}".replace(".", ",")


def fact_sentence(s: Dict[str, Any]) -> str:
    """Phrase factuelle utilisée si l'IA est indisponible."""
    if s["upside"] is None:
        return "Pas d'objectif de cours des analystes disponible aujourd'hui."
    n = s["analystCount"]
    who = f"{n} analystes" if n else "Les analystes"
    txt = f"{who} visent en moyenne {fr(s['targetPrice'])} € à 12 mois, soit {s['upside']:+.0f} % par rapport au cours."
    if s["targetLow"] and s["targetHigh"]:
        txt += f" Leurs objectifs vont de {fr(s['targetLow'])} € à {fr(s['targetHigh'])} €."
    if s.get("signalType") == "sell":
        if s["upside"] < 0:
            txt += " Le cours dépasse déjà cet objectif moyen."
        elif s["recommendationMean"] is not None:
            txt += f" Mais leur avis global reste prudent (note {s['recommendationMean']:.1f} sur une échelle de 1 = achat fort à 5 = vente)."
    return txt


def fact_sentence_ct(s: Dict[str, Any]) -> str:
    """Phrase factuelle court terme utilisée si l'IA est indisponible."""
    rs = f"{abs(s['rs20']):.1f}".replace(".", ",") if s.get("rs20") is not None else None
    if s.get("ctSignalType") == "buy" and rs:
        return ("Tendance haussière : le cours est au-dessus de ses moyennes sur 20 et 50 séances, "
                f"et il a fait {rs} points de mieux que l'Euro Stoxx 50 sur les 20 dernières séances.")
    if s.get("ctSignalType") == "sell" and rs:
        return ("Tendance baissière : le cours est sous ses moyennes sur 20 et 50 séances, "
                f"et il a fait {rs} points de moins que l'Euro Stoxx 50 sur les 20 dernières séances.")
    return ""


# ==============================================================================
# 2 bis. Bilan : registre des signaux et mesure de leurs résultats
# ==============================================================================
# Règles (identiques pour tous les signaux, fixées à l'avance) :
# - entrée au cours d'OUVERTURE de la première séance qui suit le signal (le robot tourne avant l'ouverture) ;
# - court terme : sortie si le cours touche le niveau d'invalidation (au niveau, ou à l'ouverture si elle
#   se fait déjà en dessous), sinon à la clôture de la 15e séance ;
# - moyen terme : sortie à l'ouverture qui suit la sortie de tous les Top 3, au plus tard après 252 séances ;
# - comparaison : l'indice Euro Stoxx 50 acheté et vendu aux mêmes dates (indice hors dividendes).
def load_trades(path: str = TRADES_PATH) -> List[Dict[str, str]]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save_trades(trades: List[Dict[str, Any]], path: str = TRADES_PATH) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        w.writeheader()
        for t in trades:
            w.writerow({k: ("" if t.get(k) is None else t.get(k)) for k in TRADE_FIELDS})


def bars_after(df, after: str):
    """Séances strictement postérieures à la date ISO 'after' : liste de (date ISO, ligne)."""
    out = []
    for ts, row in df.iterrows():
        d = ts.date().isoformat() if hasattr(ts, "date") else str(ts)[:10]
        if d > after:
            out.append((d, row))
    return out


def bench_price(bench_df, day: str, field: str = "Close") -> Optional[float]:
    """Cours de l'indice ce jour-là (ou la dernière clôture connue avant, si l'indice ne cotait pas)."""
    if bench_df is None:
        return None
    best = None
    for ts, row in bench_df.iterrows():
        d = ts.date().isoformat()
        if d == day:
            return num(row.get(field))
        if d < day:
            best = num(row.get("Close"))
    return best


def update_trades(trades: List[Dict[str, Any]], histories: Dict[str, Any], bench_df) -> None:
    for t in trades:
        if t.get("status") == "clos":
            continue
        df = histories.get(t["ticker"])
        if df is None:
            continue
        sessions = int(num(t.get("sessions")) or 0)
        start = t.get("lastDate") or t["signalDate"]
        for d, row in bars_after(df, start):
            o, h, lo, c = (num(row.get(k)) for k in ("Open", "High", "Low", "Close"))
            if o is None or c is None:
                continue
            if t["status"] == "attente":
                t.update(status="ouvert", entryDate=d, entryPrice=round(o, 4),
                         benchEntry=bench_price(bench_df, d, "Open"))
                sessions = 0
            # Moyen terme : sortie décidée la veille -> exécution à l'ouverture
            if t["horizon"] == "mt" and t.get("exitSignalDate") and d > t["exitSignalDate"]:
                t.update(status="clos", exitDate=d, exitPrice=round(o, 4), exitReason="sortie des Top 3",
                         benchLast=bench_price(bench_df, d, "Open"))
                break
            sessions += 1
            stop = num(t.get("stop"))
            if t["horizon"] == "ct" and stop:
                if o <= stop:
                    t.update(status="clos", exitDate=d, exitPrice=round(o, 4),
                             exitReason="ouverture sous le niveau d'invalidation", benchLast=bench_price(bench_df, d, "Open"))
                    break
                if lo is not None and lo <= stop:
                    t.update(status="clos", exitDate=d, exitPrice=round(stop, 4),
                             exitReason="niveau d'invalidation touché", benchLast=bench_price(bench_df, d))
                    break
            limit = CT_MAX_SESSIONS if t["horizon"] == "ct" else MT_MAX_SESSIONS
            t.update(lastDate=d, lastPrice=round(c, 4), benchLast=bench_price(bench_df, d))
            if sessions >= limit:
                t.update(status="clos", exitDate=d, exitPrice=round(c, 4), exitReason=f"durée maximale ({limit} séances)")
                break
        t["sessions"] = sessions
        if t.get("status") == "clos":
            t["lastDate"], t["lastPrice"] = t["exitDate"], t["exitPrice"]


def open_new_trades(trades: List[Dict[str, Any]], stocks: List[Dict[str, Any]], as_of: str) -> None:
    active = {(t["horizon"], t["ticker"]): t for t in trades if t.get("status") != "clos"}
    for s in stocks:
        for h in ("ct", "mt"):
            views = sorted(v for v, r in s["ranks"][h].items() if r["type"] == "buy")
            t = active.get((h, s["ticker"]))
            if views and t is None:
                if h == "ct" and not s.get("ctStop"):
                    continue
                trades.append({
                    "id": f"{h}-{s['ticker']}-{as_of}", "horizon": h, "ticker": s["ticker"], "name": s["name"],
                    "views": "|".join(views), "signalDate": as_of, "stop": s.get("ctStop") if h == "ct" else None,
                    "status": "attente", "sessions": 0,
                })
            elif t is not None and h == "mt":
                if views:
                    t["exitSignalDate"] = None   # toujours dans un Top 3 : on garde
                elif not t.get("exitSignalDate"):
                    t["exitSignalDate"] = as_of  # sorti de tous les Top 3 : on vendra à la prochaine ouverture
            if t is not None and views:
                t["views"] = "|".join(sorted(set(filter(None, (t.get("views") or "").split("|"))) | set(views)))


def trade_returns(t: Dict[str, Any]):
    e, last = num(t.get("entryPrice")), num(t.get("exitPrice") if t.get("status") == "clos" else t.get("lastPrice"))
    be, bl = num(t.get("benchEntry")), num(t.get("benchLast"))
    r = pct(last, e) if e and last else None
    b = pct(bl, be) if be and bl else None
    return r, b


def summarize_trades(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    def stats(items):
        rs = [trade_returns(t) for t in items]
        rs = [(r, b) for r, b in rs if r is not None and b is not None]
        if not rs:
            return {"count": len(items), "measured": 0}
        n = len(rs)
        avg = sum(r for r, _ in rs) / n
        avg_b = sum(b for _, b in rs) / n
        return {
            "count": len(items), "measured": n,
            "winRate": round(100 * sum(r > 0 for r, _ in rs) / n, 1),
            "beatRate": round(100 * sum(r > b for r, b in rs) / n, 1),
            "avgReturn": round(avg, 2), "avgBench": round(avg_b, 2), "avgExcess": round(avg - avg_b, 2),
            "best": round(max(r for r, _ in rs), 2), "worst": round(min(r for r, _ in rs), 2),
            "reliable": n >= MIN_TRADES_FOR_CONFIDENCE,
        }

    out: Dict[str, Any] = {"minTradesForConfidence": MIN_TRADES_FOR_CONFIDENCE, "horizons": {}}
    for h in ("ct", "mt"):
        hs = [t for t in trades if t["horizon"] == h]
        closed = [t for t in hs if t.get("status") == "clos"]
        opened = [t for t in hs if t.get("status") == "ouvert"]
        by_view = {}
        for v in VIEWS:
            by_view[v] = {
                "closed": stats([t for t in closed if v in (t.get("views") or "").split("|")]),
                "open": stats([t for t in opened if v in (t.get("views") or "").split("|")]),
            }
        rows = []
        for t in sorted(hs, key=lambda t: (t.get("status") == "clos", t.get("exitDate") or "", t.get("signalDate")), reverse=False):
            r, b = trade_returns(t)
            rows.append({k: t.get(k) for k in ("id", "ticker", "name", "views", "status", "signalDate", "entryDate",
                                                "entryPrice", "exitDate", "exitPrice", "exitReason", "stop", "lastPrice")}
                        | {"sessions": int(num(t.get("sessions")) or 0),
                           "returnPct": None if r is None else round(r, 2),
                           "benchPct": None if b is None else round(b, 2)})
        # les 60 plus récents (en cours d'abord, puis clos du plus récent au plus ancien)
        rows.sort(key=lambda x: (x["status"] == "clos", "" if x["status"] != "clos" else "~" + (x["exitDate"] or "")), reverse=False)
        open_rows = [x for x in rows if x["status"] != "clos"]
        closed_rows = sorted([x for x in rows if x["status"] == "clos"], key=lambda x: x["exitDate"] or "", reverse=True)
        out["horizons"][h] = {"byView": by_view, "trades": (open_rows + closed_rows)[:80],
                              "pending": sum(t.get("status") == "attente" for t in hs)}
    return out


# ==============================================================================
# 3. Actualités (flux RSS)
# ==============================================================================
def fetch_macro_headlines(limit_per_feed: int = 6) -> List[str]:
    headlines = []
    for source, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:limit_per_feed]:
                title = getattr(entry, "title", "").strip()
                if title:
                    headlines.append(f"[{source}] {title}")
        except Exception as e:
            logger.warning(f"Flux RSS illisible ({source}) : {e}")
    return headlines[:24]


# ==============================================================================
# 4. Explications par l'IA (Gemini) — commentaires uniquement
# ==============================================================================
SYSTEM_INSTRUCTION = (
    "Tu rédiges des explications pédagogiques en français simple pour un investisseur débutant "
    "qui utilise un PEA chez XTB. Règles strictes : "
    "1) Tu n'inventes AUCUN chiffre : tu n'utilises que les nombres présents dans les données fournies. "
    "2) Tu ne changes pas les signaux. Moyen terme ('signalType') : 'buy' = parmi les mieux notées par les analystes, "
    "'sell' = à surveiller (consensus prudent ou cours au-dessus de l'objectif), 'neutral' = suivie. "
    "Court terme ('ctSignalType') : 'buy' = tendance haussière et meilleure que l'Euro Stoxx 50 sur 20 séances, "
    "'sell' = tendance baissière et moins bonne que l'indice, 'neutral' = rien de net. "
    "3) Tu ne cites une actualité que si elle figure dans les titres fournis ; sinon tu écris qu'aucune "
    "actualité marquante n'a été relevée. 4) Pas de promesse de gain, pas d'injonction d'acheter ou de vendre. "
    "5) Ne cite jamais un chiffre que 'dataWarnings' signale comme incertain ou à vérifier (par exemple un dividende). "
    "Réponds UNIQUEMENT en JSON valide : {'macroSummary': {'headline': str, 'summary': str}, "
    "'stocks': [{'id': str, 'simpleReason': str (moyen terme, 2 phrases max), "
    "'shortTermReason': str (court terme, 2 phrases max, chaîne vide si ctSignalType vaut 'neutral'), "
    "'newsSentiment': entier de -2 à 2, 'pressHeadline': str, 'pressDetails': str, 'catalysts': [str], 'risks': [str]}]}"
)


def explain_with_gemini(stocks: List[Dict[str, Any]], macro_headlines: List[str]) -> Optional[Dict[str, Any]]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.warning("GEMINI_API_KEY absente : explications factuelles sans IA.")
        return None
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        logger.warning("Bibliothèque google-genai absente : explications factuelles sans IA.")
        return None

    payload = {
        "date": date.today().isoformat(),
        "macro_headlines": macro_headlines,
        "stocks": [
            {k: s[k] for k in (
                "id", "name", "sector", "price", "perf1M", "perf3M", "perf6M", "signalType", "groupLabels",
                "ctSignalType", "trend", "perf5", "perf20", "rs20", "rsi14", "targetRevision30d",
                "targetPrice", "targetLow", "targetHigh", "upside", "analystCount",
                "ratingsBreakdown", "dividendYieldPct", "dataWarnings", "rawHeadlines",
            )}
            for s in stocks
        ],
    }
    client = genai.Client(api_key=api_key)
    for model_name in ("gemini-3.5-flash-lite", "gemini-3.5-flash"):
        for attempt in range(3):
            try:
                logger.info(f"Explications IA avec {model_name} (essai {attempt + 1}/3)…")
                resp = client.models.generate_content(
                    model=model_name,
                    contents="Données du jour :\n" + json.dumps(payload, ensure_ascii=False),
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                return json.loads(resp.text)
            except Exception as e:
                wait = 5 * (attempt + 1)
                logger.warning(f"{model_name} indisponible ({e}). Nouvel essai dans {wait}s…")
                time.sleep(wait)
    logger.warning("IA indisponible : explications factuelles sans IA.")
    return None


# ==============================================================================
# 5. Assemblage et écriture de data.json
# ==============================================================================
def run_daily_pipeline() -> None:
    logger.info("=== Mise à jour quotidienne EuroPulse XTB ===")
    previous = None
    if os.path.exists(OUTPUT_JSON_PATH):
        try:
            with open(OUTPUT_JSON_PATH, encoding="utf-8") as f:
                previous = json.load(f)
        except Exception as e:
            logger.warning(f"Ancien data.json ignoré : {e}")

    today = date.today()
    universe = load_universe()
    logger.info(f"{len(universe)} actions dans {UNIVERSE_CSV_PATH}")
    histories = download_histories([m["ticker"] for m in universe] + [BENCHMARK_TICKER])
    bench = technicals(histories[BENCHMARK_TICKER]) if BENCHMARK_TICKER in histories else {}
    if not bench:
        logger.warning("Euro Stoxx 50 indisponible : pas de classement court terme aujourd'hui.")
    logger.info(f"Historiques reçus pour {len(histories)} actions")

    stocks, missing = [], []
    for meta in universe:
        d = fetch_stock_market_data(meta, histories.get(meta["ticker"]))
        if d:
            stocks.append(d)
        else:
            missing.append(meta["ticker"])
        time.sleep(0.3)
    if not stocks:
        raise RuntimeError("Aucune donnée boursière collectée : data.json n'est pas modifié.")
    if missing:
        logger.warning(f"Sans données ({len(missing)}) : {', '.join(missing)}")

    history_rows = load_history()
    add_target_revisions(stocks, history_rows, today)
    add_short_term_fields(stocks, bench)
    compute_signals(stocks, previous, today)
    to_explain = select_for_ai(stocks)
    fetch_company_headlines(to_explain)
    macro_headlines = fetch_macro_headlines()
    ai = explain_with_gemini(to_explain, macro_headlines) or {}
    ai_by_id = {x.get("id"): x for x in ai.get("stocks", []) if isinstance(x, dict)}

    final = []
    for s in stocks:
        a = ai_by_id.get(s["id"], {})
        sentiment = a.get("newsSentiment")
        sentiment = int(sentiment) if isinstance(sentiment, (int, float)) and -2 <= sentiment <= 2 else None
        out = {k: v for k, v in s.items() if k != "rawHeadlines"}
        out.update({
            "simpleReason": a.get("simpleReason") or fact_sentence(s),
            "shortTermReason": a.get("shortTermReason") or fact_sentence_ct(s),
            "newsSentiment": sentiment,
            "pressAndRumors": {
                "headline": a.get("pressHeadline") or (s["rawHeadlines"][0] if s["rawHeadlines"] else "Aucune actualité marquante relevée"),
                "details": a.get("pressDetails") or "",
                "sources": s["rawHeadlines"],
            },
            "aiAnalysis": {
                "catalysts": [c for c in a.get("catalysts", []) if isinstance(c, str)][:4],
                "risks": [r for r in a.get("risks", []) if isinstance(r, str)][:4],
            },
            "aiExplained": bool(a),
            "peaEligible": s["peaEligible"],
            "fractionalXTB": s["fractionalXTB"],
            "verifiedInXTB": s["verifiedInXTB"],
        })
        final.append(out)

    save_history(history_rows, stocks, today)

    # Bilan : date des dernières cotations connues = date du signal
    bench_df = histories.get(BENCHMARK_TICKER)
    as_of = bench_df.index[-1].date().isoformat() if bench_df is not None and len(bench_df) else today.isoformat()
    trades = load_trades()
    update_trades(trades, histories, bench_df)
    open_new_trades(trades, stocks, as_of)
    save_trades(trades)
    track_record = summarize_trades(trades)
    now = datetime.now(timezone.utc)
    output = {
        "schemaVersion": 3,
        "updatedAt": now.strftime("%d/%m/%Y à %H:%M UTC"),
        "isoTimestamp": now.isoformat(),
        "rules": {
            "minAnalysts": MIN_ANALYSTS_FOR_RANKING,
            "fullConfidenceAnalysts": FULL_CONFIDENCE_ANALYSTS,
            "buyMaxRecoMean": BUY_MAX_RECO_MEAN,
            "avoidMinRecoMean": AVOID_MIN_RECO_MEAN,
            "suspectUpsideMax": SUSPECT_UPSIDE_MAX,
            "revisionDays": REVISION_TARGET_DAYS,
            "revisionCap": REVISION_CAP,
            "ctMinDailyValueMEUR": CT_MIN_DAILY_VALUE_MEUR,
            "ctRsiMin": CT_RSI_MIN, "ctRsiMax": CT_RSI_MAX,
            "ctStopAtrMult": CT_STOP_ATR_MULT, "ctMaxSessions": CT_MAX_SESSIONS,
        },
        "benchmark": {"name": "Euro Stoxx 50", "perf5": bench.get("perf5") and round(bench["perf5"], 1),
                      "perf20": bench.get("perf20") and round(bench["perf20"], 1),
                      "perf60": bench.get("perf60") and round(bench["perf60"], 1)},
        "historyDays": len({r.get("date") for r in history_rows} | {today.isoformat()}),
        "macroSummary": ai.get("macroSummary") or {
            "headline": "Synthèse de l'actualité indisponible aujourd'hui",
            "summary": "Les cours et les objectifs des analystes ont bien été mis à jour ; seule l'analyse de l'actualité par l'IA n'a pas pu être produite.",
        },
        "macroHeadlines": macro_headlines,
        "missingTickers": missing,
        "trackRecord": track_record,
        "universeSize": len(universe),
        "stocks": final,
    }
    with open(OUTPUT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    logger.info(f"=== {len(final)} actions enregistrées dans {OUTPUT_JSON_PATH} ===")


if __name__ == "__main__":
    run_daily_pipeline()
