"""
EuroPulse XTB — mise à jour quotidienne de data.json

Principes (étape 1 « données fiables ») :
- Aucun chiffre inventé : si une donnée manque, elle vaut None et le site affiche « N/C ».
- Les signaux (mieux notées / à surveiller) sont calculés par le code, de façon transparente.
- L'IA (Gemini) n'écrit que des explications à partir des chiffres et des titres fournis ;
  elle ne choisit pas les signaux et ne fournit aucun chiffre.
"""
import os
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

# Suffixes Yahoo -> suffixes utilisés dans l'application XTB (à confirmer dans l'app)
YAHOO_TO_XTB_SUFFIX = {
    ".PA": ".FR", ".AS": ".NL", ".DE": ".DE", ".MC": ".ES",
    ".MI": ".IT", ".BR": ".BE", ".LS": ".PT", ".HE": ".FI",
}

# Univers provisoire (l'étape 2 le déplacera dans universe.csv et l'élargira)
XTB_EUROPEAN_UNIVERSE = [
    {"id": "ifx", "ticker": "IFX.DE", "name": "Infineon Technologies", "country": "DE", "sector": "Puces électroniques & IA"},
    {"id": "vie", "ticker": "VIE.PA", "name": "Veolia Environnement", "country": "FR", "sector": "Eau, Déchets & Énergie"},
    {"id": "su", "ticker": "SU.PA", "name": "Schneider Electric", "country": "FR", "sector": "Électrification & Data Centers"},
    {"id": "aca", "ticker": "ACA.PA", "name": "Crédit Agricole S.A.", "country": "FR", "sector": "Banque & Assurance"},
    {"id": "engi", "ticker": "ENGI.PA", "name": "Engie", "country": "FR", "sector": "Électricité, Gaz & Renouvelables"},
    {"id": "san", "ticker": "SAN.MC", "name": "Banco Santander", "country": "ES", "sector": "Banque (Espagne & Amérique latine)"},
    {"id": "ora", "ticker": "ORA.PA", "name": "Orange", "country": "FR", "sector": "Télécoms (France & Afrique)"},
    # Données lues sur la cotation de Milan (bien mieux couverte par les analystes chez Yahoo) ; achat via la ligne de Paris
    {"id": "stla", "ticker": "STLAM.MI", "xtbCode": "STLAP.FR", "name": "Stellantis N.V.", "country": "NL", "sector": "Automobile (Peugeot, Fiat, Jeep)"},
    {"id": "tep", "ticker": "TEP.PA", "name": "Teleperformance", "country": "FR", "sector": "Centres d'appels & Service client"},
    {"id": "ker", "ticker": "KER.PA", "name": "Kering", "country": "FR", "sector": "Luxe (Gucci, Saint Laurent)"},
    {"id": "ai", "ticker": "AI.PA", "name": "Air Liquide", "country": "FR", "sector": "Gaz industriels & Hydrogène"},
    {"id": "asml", "ticker": "ASML.AS", "name": "ASML Holding", "country": "NL", "sector": "Machines pour puces"},
    {"id": "tte", "ticker": "TTE.PA", "name": "TotalEnergies", "country": "FR", "sector": "Énergie"},
    {"id": "sap", "ticker": "SAP.DE", "name": "SAP SE", "country": "DE", "sector": "Logiciels & Cloud"},
]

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


def fetch_stock_market_data(meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    symbol = meta["ticker"]
    warnings: List[str] = []
    try:
        tk = yf.Ticker(symbol)
        hist = tk.history(period="6mo", interval="1d")
        if hist.empty or len(hist) < 25:
            logger.warning(f"Historique insuffisant pour {symbol}")
            return None

        closes = hist["Close"].dropna()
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

        info = tk.info or {}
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

        headlines = []
        for item in (tk.news or [])[:4]:
            content = item.get("content", item)
            title = content.get("title") or item.get("title")
            if title:
                headlines.append(title)

        categories = ["eurozone"]
        if price < MAX_PRICE_PRIORITY_EUR:
            categories.append("under50")
        # NB : l'appartenance au CAC 40 sera une colonne de universe.csv (étape 2).

        r1 = lambda x: round(x, 1) if x is not None else None
        r2 = lambda x: round(x, 2) if x is not None else None
        return {
            **meta,
            "xtbCode": meta.get("xtbCode") or xtb_code(symbol),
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
            "rawHeadlines": headlines,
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


def compute_signals(stocks: List[Dict[str, Any]], previous: Optional[Dict[str, Any]]) -> None:
    today = date.today()

    def rankable(s):
        return (
            s["upside"] is not None
            and not s["isSuspect"]
            and (s["analystCount"] or 0) >= MIN_ANALYSTS_FOR_RANKING
        )

    buy_pool = [
        s for s in stocks
        if rankable(s) and s["upside"] > 0
        and (s["recommendationMean"] is None or s["recommendationMean"] <= BUY_MAX_RECO_MEAN)
    ]
    buy_pool.sort(key=analyst_score, reverse=True)
    buys = {s["id"]: i + 1 for i, s in enumerate(buy_pool[:TOP_N])}

    avoid_pool = [
        s for s in stocks
        if rankable(s) and s["id"] not in buys
        and (s["upside"] < 0 or (s["recommendationMean"] or 0) >= AVOID_MIN_RECO_MEAN)
    ]
    avoid_pool.sort(key=lambda s: s["upside"])
    avoids = {s["id"]: i + 1 for i, s in enumerate(avoid_pool[:TOP_N])}

    prev_by_id = {}
    if previous and isinstance(previous.get("stocks"), list):
        prev_by_id = {p.get("id"): p for p in previous["stocks"]}

    for s in stocks:
        if s["id"] in buys:
            sig, rank = "buy", buys[s["id"]]
        elif s["id"] in avoids:
            sig, rank = "sell", avoids[s["id"]]
        else:
            sig, rank = "neutral", None
        s["signalType"], s["topRank"] = sig, rank

        # Date de début du signal : conservée tant que le signal ne change pas
        p = prev_by_id.get(s["id"], {})
        since = p.get("signalSince") if p.get("signalType") == sig else None
        try:
            since_d = date.fromisoformat(since) if since else today
        except ValueError:
            since_d = today
        s["signalSince"] = since_d.isoformat() if sig != "neutral" else None
        s["streakDays"] = (today - since_d).days if sig != "neutral" else 0
        s["analystScore"] = round(analyst_score(s), 1) if rankable(s) else None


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
    "2) Tu ne changes pas les signaux : 'buy' = parmi les mieux notées par les analystes, "
    "'sell' = à surveiller (consensus prudent ou cours au-dessus de l'objectif), 'neutral' = suivie. "
    "Ton explication doit être cohérente avec le signal ET avec le potentiel indiqué. "
    "3) Tu ne cites une actualité que si elle figure dans les titres fournis ; sinon tu écris qu'aucune "
    "actualité marquante n'a été relevée. 4) Pas de promesse de gain, pas d'injonction d'acheter ou de vendre. "
    "Réponds UNIQUEMENT en JSON valide : {'macroSummary': {'headline': str, 'summary': str}, "
    "'stocks': [{'id': str, 'simpleReason': str (2 phrases max), 'newsSentiment': entier de -2 à 2, "
    "'pressHeadline': str, 'pressDetails': str, 'catalysts': [str], 'risks': [str]}]}"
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
                "id", "name", "sector", "price", "perf1M", "perf3M", "perf6M", "signalType",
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

    stocks = []
    for meta in XTB_EUROPEAN_UNIVERSE:
        logger.info(f"Données de marché : {meta['name']} ({meta['ticker']})")
        d = fetch_stock_market_data(meta)
        if d:
            stocks.append(d)
        time.sleep(0.4)
    if not stocks:
        raise RuntimeError("Aucune donnée boursière collectée : data.json n'est pas modifié.")

    compute_signals(stocks, previous)
    macro_headlines = fetch_macro_headlines()
    ai = explain_with_gemini(stocks, macro_headlines) or {}
    ai_by_id = {x.get("id"): x for x in ai.get("stocks", []) if isinstance(x, dict)}

    final = []
    for s in stocks:
        a = ai_by_id.get(s["id"], {})
        sentiment = a.get("newsSentiment")
        sentiment = int(sentiment) if isinstance(sentiment, (int, float)) and -2 <= sentiment <= 2 else None
        out = {k: v for k, v in s.items() if k != "rawHeadlines"}
        out.update({
            "simpleReason": a.get("simpleReason") or fact_sentence(s),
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
        })
        final.append(out)

    now = datetime.now(timezone.utc)
    output = {
        "schemaVersion": 2,
        "updatedAt": now.strftime("%d/%m/%Y à %H:%M UTC"),
        "isoTimestamp": now.isoformat(),
        "rules": {
            "minAnalysts": MIN_ANALYSTS_FOR_RANKING,
            "fullConfidenceAnalysts": FULL_CONFIDENCE_ANALYSTS,
            "buyMaxRecoMean": BUY_MAX_RECO_MEAN,
            "avoidMinRecoMean": AVOID_MIN_RECO_MEAN,
            "suspectUpsideMax": SUSPECT_UPSIDE_MAX,
        },
        "macroSummary": ai.get("macroSummary") or {
            "headline": "Synthèse de l'actualité indisponible aujourd'hui",
            "summary": "Les cours et les objectifs des analystes ont bien été mis à jour ; seule l'analyse de l'actualité par l'IA n'a pas pu être produite.",
        },
        "macroHeadlines": macro_headlines,
        "stocks": final,
    }
    with open(OUTPUT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    logger.info(f"=== {len(final)} actions enregistrées dans {OUTPUT_JSON_PATH} ===")


if __name__ == "__main__":
    run_daily_pipeline()
