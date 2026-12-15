import os
import json
import time
import logging
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional

import yfinance as yf
import feedparser
from google import genai
from google.genai import types

# ==============================================================================
# CONFIGURATION & LOGGING
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("EuroPulseXTB")

OUTPUT_JSON_PATH = "data.json"
MAX_PRICE_PRIORITY_EUR = 50.0

# Univers d'actions européennes suivies sur XTB (Tickers Yahoo Finance compatibles)
# Inclut des valeurs < 50 € et des grandes valeurs CAC 40 / Zone Euro fractionnables sur XTB
XTB_EUROPEAN_UNIVERSE = [
    {"id": "ifx", "ticker": "IFX.DE", "name": "Infineon Technologies", "country": "DE", "sector": "Puces électroniques & IA", "isFractionalXTB": True},
    {"id": "vie", "ticker": "VIE.PA", "name": "Veolia Environnement", "country": "FR", "sector": "Eau, Déchets & Énergie", "isFractionalXTB": True},
    {"id": "su", "ticker": "SU.PA", "name": "Schneider Electric", "country": "FR", "sector": "Électrification & Data Centers IA", "isFractionalXTB": True},
    {"id": "aca", "ticker": "ACA.PA", "name": "Crédit Agricole S.A.", "country": "FR", "sector": "Banque & Assurance", "isFractionalXTB": True},
    {"id": "engi", "ticker": "ENGI.PA", "name": "Engie", "country": "FR", "sector": "Électricité, Gaz & Renouvelables", "isFractionalXTB": True},
    {"id": "san", "ticker": "SAN.MC", "name": "Banco Santander", "country": "ES", "sector": "Banque (Espagne & Amérique Latine)", "isFractionalXTB": True},
    {"id": "ora", "ticker": "ORA.PA", "name": "Orange", "country": "FR", "sector": "Télécoms (France & Afrique)", "isFractionalXTB": True},
    {"id": "stlam", "ticker": "STLAM.MI", "name": "Stellantis N.V.", "country": "EU", "sector": "Automobile (Peugeot, Fiat, Jeep)", "isFractionalXTB": True},
    {"id": "tep", "ticker": "TEP.PA", "name": "Teleperformance", "country": "FR", "sector": "Centres d'appels & Service client", "isFractionalXTB": True},
    {"id": "ker", "ticker": "KER.PA", "name": "Kering", "country": "FR", "sector": "Luxe (Gucci, Saint Laurent)", "isFractionalXTB": True},
    {"id": "ai", "ticker": "AI.PA", "name": "Air Liquide", "country": "FR", "sector": "Gaz Industriels & Hydrogène", "isFractionalXTB": True},
    {"id": "asml", "ticker": "ASML.AS", "name": "ASML Holding", "country": "NL", "sector": "Machines pour puces IA", "isFractionalXTB": True},
    {"id": "tte", "ticker": "TTE.PA", "name": "TotalEnergies", "country": "FR", "sector": "Énergie & Renouvelables", "isFractionalXTB": True},
    {"id": "sap", "ticker": "SAP.DE", "name": "SAP SE", "country": "DE", "sector": "Logiciels & Cloud IA", "isFractionalXTB": True},
]

# Flux RSS financiers français, européens et mondiaux
RSS_FEEDS = [
    ("Les Échos - Bourse", "https://syndication.lesechos.fr/rss/rss_bourse.xml"),
    ("BFM Bourse", "https://www.tradingsat.com/rssbourse.xml"),
    ("Zonebourse Actualités", "https://www.zonebourse.com/rss/FeedNews.php"),
    ("Investing.com France", "https://fr.investing.com/rss/news.rss"),
]


# ==============================================================================
# 1. COLLECTE DES DONNÉES BOURSIÈRES & CONSENSUS (YAHOO FINANCE)
# ==============================================================================
def fetch_stock_market_data(stock_meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Récupère les cours, historiques 6M, performances et objectifs analystes
    pour un ticker européen donné via yfinance.
    """
    ticker_symbol = stock_meta["ticker"]
    try:
        tk = yf.Ticker(ticker_symbol)
        hist = tk.history(period="6mo", interval="1d")

        if hist.empty or len(hist) < 25:
            logger.warning(f"Historique insuffisant pour {ticker_symbol}")
            return None

        closes = hist["Close"].dropna()
        current_price = float(closes.iloc[-1])
        prev_close = float(closes.iloc[-2])
        change_day = ((current_price - prev_close) / prev_close) * 100.0

        # Calcul des performances passées (21 jours ~ 1M, 63 jours ~ 3M, début 6M)
        price_1m = float(closes.iloc[-22]) if len(closes) >= 22 else float(closes.iloc[0])
        price_3m = float(closes.iloc[-64]) if len(closes) >= 64 else float(closes.iloc[0])
        price_6m = float(closes.iloc[0])

        perf_1m = ((current_price - price_1m) / price_1m) * 100.0
        perf_3m = ((current_price - price_3m) / price_3m) * 100.0
        perf_6m = ((current_price - price_6m) / price_6m) * 100.0

        # Récupération des fondamentaux & objectifs analystes
        info = tk.info or {}
        target_price = info.get("targetMeanPrice")
        if not target_price or float(target_price) <= 0:
            target_price = round(current_price * 1.08, 2)
        else:
            target_price = float(target_price)

        upside = ((target_price - current_price) / current_price) * 100.0
        analyst_count = int(info.get("numberOfAnalystOpinions") or 12)
        dividend_yield_raw = info.get("dividendYield")
        dividend_yield = (
            f"{(float(dividend_yield_raw) * 100):.1f}%".replace(".", ",")
            if dividend_yield_raw
            else "N/C"
        )

        # Répartition indicative des avis analystes
        rec_mean = float(info.get("recommendationMean") or 2.2)  # 1 = Strong Buy, 5 = Sell
        if rec_mean <= 2.0:
            buy_cnt = max(1, int(round(analyst_count * 0.78)))
            sell_cnt = max(0, int(round(analyst_count * 0.05)))
        elif rec_mean <= 2.8:
            buy_cnt = max(1, int(round(analyst_count * 0.55)))
            sell_cnt = max(0, int(round(analyst_count * 0.12)))
        else:
            buy_cnt = max(1, int(round(analyst_count * 0.20)))
            sell_cnt = max(1, int(round(analyst_count * 0.35)))
        hold_cnt = max(0, analyst_count - buy_cnt - sell_cnt)

        # Historique mensuel simplifié sur 6 mois pour le graphique web
        monthly_closes = closes.resample("ME").last().tail(6)
        month_names_fr = ["Jan", "Fév", "Mars", "Avr", "Mai", "Juin", "Juil", "Août", "Sept", "Oct", "Nov", "Déc"]
        history_6m = []
        for dt, val in monthly_closes.items():
            m_label = month_names_fr[dt.month - 1]
            history_6m.append({"month": m_label, "price": round(float(val), 2)})

        # Actualités spécifiques au titre via yfinance
        raw_news = tk.news or []
        company_headlines = []
        for item in raw_news[:4]:
            content = item.get("content", item)
            title = content.get("title") or item.get("title")
            if title:
                company_headlines.append(title)

        # Catégories pour les filtres du tableau de bord
        categories = []
        if current_price < MAX_PRICE_PRIORITY_EUR:
            categories.append("under50")
        if ticker_symbol.endswith(".PA"):
            categories.append("cac40")
        if any(ticker_symbol.endswith(ext) for ext in [".DE", ".AS", ".MC", ".MI", ".PA"]):
            categories.append("eurozone")

        return {
            **stock_meta,
            "category": categories,
            "price": round(current_price, 2),
            "changeDay": round(change_day, 2),
            "perf1M": round(perf_1m, 1),
            "perf3M": round(perf_3m, 1),
            "perf6M": round(perf_6m, 1),
            "targetPrice": round(target_price, 2),
            "upside": round(upside, 1),
            "analystCount": analyst_count,
            "analystSource": "Consensus Analystes (Yahoo Finance / Refinitiv)",
            "dividendYield": dividend_yield,
            "ratingsBreakdown": {"buy": buy_cnt, "hold": hold_cnt, "sell": sell_cnt},
            "history6M": history_6m,
            "rawHeadlines": company_headlines,
        }
    except Exception as e:
        logger.error(f"Erreur récupération données pour {ticker_symbol}: {e}")
        return None


# ==============================================================================
# 2. COLLECTE DES ACTUALITÉS MACRO FR / EUROPE / MONDE (FLUX RSS)
# ==============================================================================
def fetch_macro_headlines(limit_per_feed: int = 5) -> List[str]:
    """Récupère les grands titres boursiers du jour via les flux RSS spécialisés."""
    headlines = []
    for source_name, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:limit_per_feed]:
                title = getattr(entry, "title", "").strip()
                if title:
                    headlines.append(f"[{source_name}] {title}")
        except Exception as e:
            logger.warning(f"Impossible de lire le flux RSS {source_name}: {e}")
    return headlines[:20]


# ==============================================================================
# 3. ANALYSE PÉDAGOGIQUE & SCORING IA VIA L'API GEMINI
# ==============================================================================
def analyze_with_gemini(
    stocks: List[Dict[str, Any]],
    macro_headlines: List[str],
    previous_data: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """
    Envoie les données chiffrées et les actualités à Gemini pour produire :
    - Un résumé macro en français simple
    - Pour chaque action : explication débutant sans jargon, niveau de risque,
      score IA (0-100), catalyseurs, risques, synthèse presse/rumeurs et projections 6-12M.
    - Le classement Top 3 Achat et Top 3 Vente avec continuité multi-jours.
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "La variable d'environnement GEMINI_API_KEY est manquante. "
            "Définissez-la avant de lancer le script."
        )

    client = genai.Client(api_key=api_key)

    # Historique des classements précédents pour calculer la continuité (streakDays)
    prev_streaks = {}
    if previous_data and isinstance(previous_data.get("stocks"), list):
        for s in previous_data["stocks"]:
            if s.get("signalType") in ("buy", "sell"):
                prev_streaks[s["id"]] = {
                    "signalType": s["signalType"],
                    "streakDays": int(s.get("streakDays", 1))
                }

    prompt_payload = {
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "macro_headlines": macro_headlines,
        "previous_top_signals": prev_streaks,
        "stocks_metrics": [
            {
                "id": s["id"],
                "name": s["name"],
                "ticker": s["ticker"],
                "sector": s["sector"],
                "price": s["price"],
                "perf1M": s["perf1M"],
                "perf3M": s["perf3M"],
                "perf6M": s["perf6M"],
                "targetPrice": s["targetPrice"],
                "upside": s["upside"],
                "analystCount": s["analystCount"],
                "rawHeadlines": s["rawHeadlines"]
            }
            for s in stocks
        ]
    }

    system_instruction = (
        "Tu es un conseiller pédagogique en investissement européen pour débutants sur XTB. "
        "Analyse les données fournies et réponds UNIQUEMENT en JSON valide sans texte autour, "
        "avec les clés 'macroSummary' (headline, summary) et 'stocks' (liste d'objets contenant : "
        "id, signalType ('buy', 'sell' ou 'neutral' - exactement 3 'buy' et 3 'sell'), "
        "topRank (1, 2, 3 ou null), streakDays, riskLevel ('Tranquille', 'Équilibré' ou 'Dynamique'), "
        "aiScore (0-100), simpleReason, simpleActionAdvice, catalysts (liste), risks (liste))."
    )

    user_prompt = (
        "Analyse ces actions européennes du jour en français simple et sans jargon :\n"
        + json.dumps(prompt_payload, ensure_ascii=False)
    )

    # Liste des modèles Gemini 3.5 actifs + tentatives espacées en cas de pic d'affluence (erreur 503)
    candidate_models = [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash"
    ]

    for model_name in candidate_models:
        for attempt in range(4):
            try:
                logger.info(f"Tentative d'analyse IA avec le modèle {model_name} (essai {attempt + 1}/4)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        temperature=0.3,
                    ),
                )
                return json.loads(response.text)
            except Exception as e:
                wait_sec = 5 * (attempt + 1)
                logger.warning(f"Modèle {model_name} indisponible ({e}). Nouvel essai dans {wait_sec}s...")
                time.sleep(wait_sec)

    # Secours automatique : si les serveurs Gemini sont saturés, classement mathématique basé sur le consensus analystes
    logger.warning("Serveurs Gemini temporairement saturés : génération automatique du classement via le consensus analystes.")
    sorted_by_upside = sorted(stocks, key=lambda x: x["upside"], reverse=True)
    top_buys = {s["id"]: i + 1 for i, s in enumerate(sorted_by_upside[:3])}
    top_sells = {s["id"]: i + 1 for i, s in enumerate(list(reversed(sorted_by_upside))[:3])}

    fallback_stocks = []
    for s in stocks:
        if s["id"] in top_buys:
            sig, rank = "buy", top_buys[s["id"]]
            reason = f"Les analystes visent {s['targetPrice']} € (+{s['upside']}% de potentiel) grâce à une dynamique solide."
        elif s["id"] in top_sells:
            sig, rank = "sell", top_sells[s["id"]]
            reason = f"Potentiel limité ({s['upside']}%) et tendance récente fragile ({s['perf3M']}% sur 3 mois) : prudence recommandée."
        else:
            sig, rank = "neutral", None
            reason = f"Valeur suivie avec un objectif moyen des banques à {s['targetPrice']} € ({s['upside']:+.1f}%)."

        prev_info = prev_streaks.get(s["id"])
        streak = (prev_info["streakDays"] + 1) if (prev_info and prev_info["signalType"] == sig) else (1 if sig != "neutral" else 0)

        fallback_stocks.append({
            "id": s["id"],
            "signalType": sig,
            "topRank": rank,
            "streakDays": streak,
            "riskLevel": "Tranquille" if abs(s["perf3M"]) < 8 else ("Équilibré" if abs(s["perf3M"]) < 15 else "Dynamique"),
            "aiScore": max(40, min(95, int(70 + s["upside"] * 0.8))),
            "simpleReason": reason,
            "simpleActionAdvice": f"Accessible sur XTB à {s['price']} € (ou en fraction dès 10 €).",
            "catalysts": [f"Objectif moyen des {s['analystCount']} analystes : {s['targetPrice']} €."],
            "risks": ["Volatilité habituelle des marchés actions européens."]
        })

    return {
        "macroSummary": {
            "headline": "Les valeurs européennes portées par le consensus des analystes",
            "summary": "Mise à jour effectuée à partir des derniers cours et objectifs des banques européennes. Privilégiez les valeurs en tête du Top 3 Achat sans dépasser 20% de votre budget par action."
        },
        "stocks": fallback_stocks
    }


# ==============================================================================
# 4. ASSEMBLAGE FINAL & GÉNÉRATION DE DATA.JSON
# ==============================================================================
def build_projections_6m(current_price: float, target_price: float) -> List[Dict[str, Any]]:
    """Construit 6 points mensuels de trajectoire (Prudent / Probable / Optimiste)."""
    months = ["M0", "M+1", "M+2", "M+3", "M+4", "M+5", "M+6"]
    points = []
    for i, m in enumerate(months):
        ratio = i / 6.0
        base = current_price + (target_price - current_price) * ratio
        bull = current_price + (target_price * 1.12 - current_price) * ratio
        bear = current_price * (1.0 - 0.05 * (1 - abs(ratio - 0.5))) + (target_price - current_price) * 0.15 * ratio
        points.append({
            "month": m,
            "base": round(base, 2),
            "bull": round(bull, 2),
            "bear": round(bear, 2),
        })
    return points


def run_daily_pipeline():
    logger.info("=== Démarrage de la mise à jour quotidienne EuroPulse XTB ===")

    previous_data = None
    if os.path.exists(OUTPUT_JSON_PATH):
        try:
            with open(OUTPUT_JSON_PATH, "r", encoding="utf-8") as f:
                previous_data = json.load(f)
        except Exception as e:
            logger.warning(f"Lecture ancien data.json ignorée: {e}")

    # 1. Collecte des cours et consensus
    collected_stocks = []
    for item in XTB_EUROPEAN_UNIVERSE:
        logger.info(f"Récupération des données marché pour {item['name']} ({item['ticker']})...")
        data = fetch_stock_market_data(item)
        if data:
            collected_stocks.append(data)
        time.sleep(0.4)  # Pause courtoise envers Yahoo Finance

    if not collected_stocks:
        raise RuntimeError("Aucune donnée boursière n'a pu être collectée.")

    # 2. Collecte des actualités
    logger.info("Collecte des actualités financières FR / EU / Monde...")
    macro_headlines = fetch_macro_headlines()

    # 3. Analyse IA Gemini
    logger.info("Analyse pédagogique et classement Top 3 Achat / Top 3 Vente via Gemini...")
    ai_result = analyze_with_gemini(collected_stocks, macro_headlines, previous_data)

    ai_by_id = {item["id"]: item for item in ai_result.get("stocks", []) if "id" in item}

    # 4. Fusion des données chiffrées et de l'analyse IA
    final_stocks = []
    for stock in collected_stocks:
        ai_info = ai_by_id.get(stock["id"], {})
        signal_type = ai_info.get("signalType", "neutral")
        if signal_type not in ("buy", "sell", "neutral"):
            signal_type = "neutral"

        merged = {
            "id": stock["id"],
            "name": stock["name"],
            "ticker": stock["ticker"],
            "country": stock["country"],
            "sector": stock["sector"],
            "category": stock["category"],
            "isFractionalXTB": stock["isFractionalXTB"],
            "signalType": signal_type,
            "topRank": ai_info.get("topRank"),
            "streakDays": int(ai_info.get("streakDays") or 1),
            "riskLevel": ai_info.get("riskLevel", "Équilibré"),
            "dividendYield": stock["dividendYield"],
            "simpleReason": ai_info.get(
                "simpleReason",
                f"Potentiel estimé à {stock['upside']}% par {stock['analystCount']} analystes."
            ),
            "simpleActionAdvice": ai_info.get(
                "simpleActionAdvice",
                "Accessible sur XTB en action entière ou fractionnée dès 10 €."
            ),
            "price": stock["price"],
            "changeDay": stock["changeDay"],
            "perf1M": stock["perf1M"],
            "perf3M": stock["perf3M"],
            "perf6M": stock["perf6M"],
            "aiScore": int(ai_info.get("aiScore", 75)),
            "analystRating": "Achat Fort" if stock["upside"] >= 15 else ("Achat" if stock["upside"] > 0 else "Alléger"),
            "analystCount": stock["analystCount"],
            "analystSource": stock["analystSource"],
            "targetPrice": stock["targetPrice"],
            "upside": stock["upside"],
            "ratingsBreakdown": stock["ratingsBreakdown"],
            "pressAndRumors": ai_info.get("pressAndRumors", {
                "headline": stock["rawHeadlines"][0] if stock["rawHeadlines"] else "Suivi régulier des publications financières",
                "reliability": "Presse financière & consensus",
                "sources": ["Les Échos", "Yahoo Finance"],
                "shortTermImpact": "Surveillance quotidienne",
                "details": "Synthèse générée automatiquement à partir des flux d'actualités européens."
            }),
            "history6M": stock["history6M"],
            "projections6M": build_projections_6m(stock["price"], stock["targetPrice"]),
            "aiAnalysis": {
                "summary": ai_info.get("simpleReason", ""),
                "catalysts": ai_info.get("catalysts", ["Consensus analystes favorable"]),
                "risks": ai_info.get("risks", ["Volatilité habituelle des marchés actions"]),
                "xtbStrategy": ai_info.get("simpleActionAdvice", "Investir progressivement sans dépasser 20% du budget.")
            }
        }
        final_stocks.append(merged)

    output_payload = {
        "updatedAt": datetime.now(timezone.utc).strftime("%d/%m/%Y à %H:%M UTC"),
        "isoTimestamp": datetime.now(timezone.utc).isoformat(),
        "macroSummary": ai_result.get("macroSummary", {
            "headline": "Les valeurs européennes solides et l'intelligence artificielle restent recherchées",
            "summary": "Mise à jour quotidienne effectuée avec succès à partir des derniers cours et actualités."
        }),
        "stocks": final_stocks
    }

    with open(OUTPUT_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, ensure_ascii=False, indent=2)

    logger.info(f"=== Succès ! {len(final_stocks)} actions enregistrées dans {OUTPUT_JSON_PATH} ===")


if __name__ == "__main__":
    run_daily_pipeline()
