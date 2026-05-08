"""
XAUUSD Market Sentiment Engine v1.0
=====================================
Analyzes XAUUSD-specific market sentiment from:
1. News impact scoring (which events move gold and in which direction)
2. Market structure shifts (CHoCH/BOS across TFs)
3. Institutional flow indicators (DXY correlation, risk-on/off)
4. Session-based sentiment patterns
5. Gold-specific fundamentals context

Gold price drivers:
  BULLISH gold: USD weakness, risk-off (fear), inflation data high,
                Fed dovish, geopolitical tension, NFP miss, CPI beat
  BEARISH gold: USD strength, risk-on, Fed hawkish, strong NFP,
                rising yields, low inflation
"""

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ── News impact map for XAUUSD ───────────────────────────────────────────────
# Each event maps to (typical_gold_direction, magnitude, description)
NEWS_IMPACT_MAP = {
    # US Economic Data
    "Non-Farm Payrolls":       ("bearish_if_strong",  3, "Strong NFP → USD up → Gold down"),
    "NFP":                     ("bearish_if_strong",  3, "Strong NFP → USD up → Gold down"),
    "CPI":                     ("bullish_if_high",    3, "High CPI → inflation fear → Gold up"),
    "Inflation":               ("bullish_if_high",    3, "High inflation → Gold hedge demand"),
    "FOMC":                    ("hawkish_bearish",    3, "Hawkish Fed → higher rates → Gold down"),
    "Federal Reserve":         ("hawkish_bearish",    3, "Fed policy drives Gold inversely"),
    "Interest Rate":           ("hawkish_bearish",    3, "Rate hike → USD up → Gold down"),
    "GDP":                     ("bearish_if_strong",  2, "Strong GDP → risk-on → Gold pressure"),
    "Retail Sales":            ("bearish_if_strong",  2, "Strong spending → USD strength"),
    "ISM":                     ("bearish_if_strong",  2, "Manufacturing strength → USD up"),
    "PMI":                     ("bearish_if_strong",  2, "PMI above 50 = USD bullish"),
    "Jobless Claims":          ("bullish_if_high",    2, "High claims → USD weak → Gold up"),
    "Unemployment":            ("bullish_if_high",    2, "High unemployment → dovish Fed"),
    "PPI":                     ("bullish_if_high",    2, "Producer prices drive CPI expectations"),
    "PCE":                     ("bullish_if_high",    2, "Fed's preferred inflation measure"),

    # Fed Speakers
    "Powell":                  ("hawkish_bearish",    2, "Fed Chair speech — watch tone"),
    "Waller":                  ("hawkish_bearish",    1, "Fed Governor — hawkish stance"),
    "Meeting Minutes":         ("hawkish_bearish",    2, "FOMC minutes reveal policy direction"),

    # Geopolitical (always bullish gold)
    "Geopolitical":            ("bullish",            3, "Geopolitical risk → safe haven Gold"),
    "War":                     ("bullish",            3, "Conflict → Gold demand surges"),
    "Sanctions":               ("bullish",            2, "Economic sanctions → uncertainty → Gold"),
    "Trade War":               ("bullish",            2, "Trade tensions → risk-off → Gold"),
    "Tariff":                  ("bullish",            2, "Tariffs → inflation + uncertainty → Gold"),

    # Other Central Banks
    "ECB":                     ("mixed",              1, "EUR/USD moves affect DXY and Gold"),
    "BOJ":                     ("mixed",              1, "JPY moves correlate with Gold"),
    "BOE":                     ("mixed",              1, "GBP/USD affects broader USD index"),
    "PBOC":                    ("bullish",            2, "China gold buying rumors move market"),

    # Dollar Index
    "DXY":                     ("inverse",            3, "DXY up = Gold down, DXY down = Gold up"),
    "Dollar":                  ("inverse",            2, "USD strength = Gold weakness"),

    # Treasury yields
    "Yields":                  ("bearish",            2, "Rising yields → opportunity cost of Gold"),
    "Treasury":                ("bearish",            2, "10Y yield rise → Gold pressure"),
    "Bonds":                   ("bearish",            1, "Bond market signals affect Gold"),
}

# ── Current sentiment scoring ────────────────────────────────────────────────
def analyze_news_sentiment(news_events: list, current_price: float) -> dict:
    """
    Score current news sentiment for XAUUSD.
    Returns comprehensive sentiment analysis.
    """
    now       = datetime.now(timezone.utc)
    bull_pts  = 0.0
    bear_pts  = 0.0
    active_events = []
    upcoming_events = []
    all_impacts = []

    for ev in news_events:
        impact = ev.get("impact","LOW")
        event  = ev.get("event","")
        ev_time= ev.get("time","")
        ev_date= ev.get("date","")
        currency = ev.get("currency","")

        # Only USD events matter for gold (and a few others)
        if currency not in ("USD","XAU","") and "gold" not in event.lower():
            if currency not in ("EUR","GBP","JPY"):  # these affect DXY
                continue

        # Determine timing
        is_active   = False
        is_upcoming = False
        hours_away  = 99
        try:
            if ev_time and "UTC" in ev_time:
                h, m   = int(ev_time.split(":")[0]), int(ev_time.split(":")[1].split()[0])
                ev_min  = h * 60 + m
                now_min = now.hour * 60 + now.minute
                diff    = ev_min - now_min
                hours_away = diff / 60
                if -1 <= diff <= 30:
                    is_active = True
                elif 0 < diff <= 120:
                    is_upcoming = True
        except: pass

        # Find matching impact
        gold_direction = None
        magnitude      = 1
        description    = ""
        for keyword, (direction, mag, desc) in NEWS_IMPACT_MAP.items():
            if keyword.lower() in event.lower():
                gold_direction = direction
                magnitude      = mag
                description    = desc
                break

        if not gold_direction:
            gold_direction = "mixed"
            magnitude      = 1 if impact == "HIGH" else 0
            description    = "Market event — watch for USD reaction"

        # Weight by impact level and timing
        weight = {"HIGH":3, "MEDIUM":1.5, "LOW":0.5}.get(impact, 1)
        if is_active:   weight *= 2.0   # active events double weight
        if is_upcoming: weight *= 1.3

        # Score direction
        if "bullish" in gold_direction:
            pts = magnitude * weight
            bull_pts += pts
        elif "bearish" in gold_direction or "hawkish" in gold_direction:
            pts = magnitude * weight
            bear_pts += pts
        elif gold_direction == "inverse":
            # Need DXY context — assume neutral
            pass

        ev_info = {
            "event":          event,
            "impact":         impact,
            "time":           ev_time,
            "gold_direction": gold_direction,
            "magnitude":      magnitude,
            "description":    description,
            "is_active":      is_active,
            "is_upcoming":    is_upcoming,
            "hours_away":     round(hours_away, 1),
        }

        if is_active:
            active_events.append(ev_info)
        elif is_upcoming:
            upcoming_events.append(ev_info)
        all_impacts.append(ev_info)

    # Overall sentiment score (-10 to +10)
    total = bull_pts + bear_pts
    if total > 0:
        sentiment_score = round((bull_pts - bear_pts) / total * 10, 2)
    else:
        sentiment_score = 0.0

    if sentiment_score >= 3:      sentiment = "strongly_bullish"
    elif sentiment_score >= 1:    sentiment = "bullish"
    elif sentiment_score <= -3:   sentiment = "strongly_bearish"
    elif sentiment_score <= -1:   sentiment = "bearish"
    else:                          sentiment = "neutral"

    return {
        "sentiment":          sentiment,
        "sentiment_score":    sentiment_score,
        "bull_points":        round(bull_pts, 2),
        "bear_points":        round(bear_pts, 2),
        "active_events":      active_events,
        "upcoming_events":    upcoming_events,
        "all_impacts":        all_impacts,
        "high_impact_active": len([e for e in active_events if e["impact"]=="HIGH"]),
        "summary":            _sentiment_summary(sentiment, active_events, upcoming_events),
    }


def _sentiment_summary(sentiment: str, active: list, upcoming: list) -> str:
    """Plain English summary of current market sentiment for gold."""
    parts = []
    if active:
        parts.append(f"ACTIVE: {', '.join(e['event'][:30] for e in active[:2])}")
    if upcoming:
        parts.append(f"UPCOMING: {', '.join(e['event'][:25] for e in upcoming[:2])}")
    sent_map = {
        "strongly_bullish": "Gold sentiment STRONGLY BULLISH — favor BUY setups",
        "bullish":          "Gold sentiment BULLISH — BUY setups preferred",
        "strongly_bearish": "Gold sentiment STRONGLY BEARISH — favor SELL setups",
        "bearish":          "Gold sentiment BEARISH — SELL setups preferred",
        "neutral":          "Gold sentiment NEUTRAL — trade structure only",
    }
    base = sent_map.get(sentiment, "Gold sentiment unclear")
    return f"{base}. {' | '.join(parts)}" if parts else base


# ── Market shift detection ────────────────────────────────────────────────────
def detect_market_shift(tfs: dict, prev_htf_bias: str) -> dict:
    """
    Detect when market is shifting direction.
    Checks for CHoCH on 1H/4H — these are the most important shifts.
    """
    shifts = []
    current_bias = None

    for tf_label in ["4h","1h","15m"]:
        tf = tfs.get(tf_label,{})
        if not tf: continue
        smc    = tf.get("smc",{})
        struct = smc.get("structure_events",[])
        for ev in struct:
            if ev["type"] == "CHoCH":
                direction = ev["direction"]
                shifts.append({
                    "tf":          tf_label,
                    "type":        "CHoCH",
                    "direction":   direction,
                    "description": ev.get("desc",""),
                    "level":       ev.get("level",0),
                    "significance": "HIGH" if tf_label in ("4h","1h") else "MEDIUM",
                })
                if tf_label in ("4h","1h"):
                    current_bias = direction

    # Detect shift from previous bias
    shift_detected = False
    shift_desc     = ""
    if prev_htf_bias and current_bias:
        prev_is_bull = "bull" in prev_htf_bias
        curr_is_bull = current_bias == "bullish"
        if prev_is_bull != curr_is_bull:
            shift_detected = True
            shift_desc = (f"Market structure shift detected: "
                          f"{'bullish' if prev_is_bull else 'bearish'} → "
                          f"{'bullish' if curr_is_bull else 'bearish'} "
                          f"(CHoCH confirmed on higher timeframe)")

    return {
        "shift_detected":   shift_detected,
        "shift_description":shift_desc,
        "choch_events":     shifts,
        "highest_tf_choch": shifts[0]["tf"] if shifts else None,
    }


# ── Session sentiment ─────────────────────────────────────────────────────────
def session_sentiment_context(session: str, htf_bias: str) -> dict:
    """
    XAUUSD session-specific sentiment context.
    Each session has characteristic behavior patterns.
    """
    contexts = {
        "Tokyo/Early Asia": {
            "character": "Accumulation + position building",
            "typical_move": "20–50 pips ranging with occasional spikes",
            "gold_tendency": "Range-bound, China/Australia demand sets tone",
            "best_setups":  "Liquidity sweeps at session highs/lows",
            "caution":      "Low volume — false breakouts common",
        },
        "Asian": {
            "character": "Continuation or reversal of Tokyo moves",
            "typical_move": "30–70 pips with clearer direction",
            "gold_tendency": "Asian central bank flows, China demand visible",
            "best_setups":  "OB reactions, FVG fills from previous session",
            "caution":      "Watch for pre-London manipulation at 07:00 UTC",
        },
        "London": {
            "character": "Highest institutional participation, trend setting",
            "typical_move": "80–150 pips strong directional moves",
            "gold_tendency": "European inflation data, ECB comments move Gold",
            "best_setups":  "All setup types, highest win rate session",
            "caution":      "First 30 min can be fake-out before real move",
        },
        "London/NY Overlap": {
            "character": "Maximum volatility, stop hunts then real move",
            "typical_move": "100–200+ pips, explosive moves",
            "gold_tendency": "US data releases drive biggest Gold moves here",
            "best_setups":  "Post-news sweeps, SNIPER only — very selective",
            "caution":      "Spreads widen on news — use limit orders",
        },
        "New York": {
            "character": "US institutional flow, strong trend continuation",
            "typical_move": "80–140 pips with US data catalysts",
            "gold_tendency": "USD strength/weakness most visible here",
            "best_setups":  "All setups, strong trend continuation",
            "caution":      "Gold often reverses 30 min before US close (19:30 UTC)",
        },
        "Late NY": {
            "character": "Position squaring, low liquidity",
            "typical_move": "20–50 pips, thin market",
            "gold_tendency": "Consolidation before Asia open",
            "best_setups":  "Counter-trend scalps only, small size",
            "caution":      "Low participation — signals less reliable",
        },
    }

    ctx = contexts.get(session, {
        "character": "Off-hours — minimal institutional flow",
        "typical_move": "10–30 pips, no clear direction",
        "gold_tendency": "Consolidation",
        "best_setups":  "None recommended",
        "caution":      "Avoid trading in off-hours",
    })

    # Bias alignment with session
    htf_bull = "bull" in htf_bias
    htf_bear = "bear" in htf_bias
    alignment = "neutral"
    if htf_bull and session in ("London","New York","London/NY Overlap"):
        alignment = "favorable"
    elif htf_bear and session in ("London","New York","London/NY Overlap"):
        alignment = "favorable"
    elif session in ("Tokyo/Early Asia","Asian"):
        alignment = "possible"
    else:
        alignment = "caution"

    return {**ctx, "session": session, "bias_alignment": alignment}
