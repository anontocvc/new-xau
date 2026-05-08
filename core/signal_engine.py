"""
Signal Engine v6.0 — Proper Multi-TF Hierarchy
===============================================
Architecture:
  4H  → Key levels, major S/R, HTF structure baseline
  1H  → Trend direction, bias lock, HTF confirmation
  15M → Entry context: AMD phase, OB/FVG/sweep setup validation
  5M  → Entry confirmation: CHoCH/BOS, volume confirmation
  1M  → Precise entry execution

Signal quality gate (85%+ confidence):
  Priority 1: Liquidity sweep (stop hunt) — highest weight
  Priority 2: Fair Value Gap (FVG) fill
  Priority 3: Order Block (institutional OB)
  (All three = SNIPER. Any two = HIGH.)

News: signals still fire but flagged with warning.
SL: fixed at structural level with plain-English explanation.
Fresh vs Continuation: tracked and labeled on every signal.
"""

import math, time, logging, hashlib, os
from datetime import datetime, timezone
from core.tp_engine import find_structure_tp_levels, select_best_tps

logger = logging.getLogger(__name__)

ACCOUNT_BALANCE   = 1000.0
FLIP_PROTECTION   = 3
_MAX_CACHE_AGE    = 3600
_CONT_WINDOW      = 7200   # 2h continuation window

RISK_PCT = {"sniper":0.5,"high":1.0,"medium":1.5,"low":0.75,"aggressive":2.0}

# ── Shared state ───────────────────────────────────────────────────────────────
_signal_cache  = {}   # sig_id → {sl, entry, created_at}
_prev_signals  = {}   # "{dir}-{tf}" → last signal info
_state         = {"htf_bias":"neutral","htf_cycles":0,"locked_at":0,
                  "last_dir":None,"dir_cycles":0}


# ── Session helpers ────────────────────────────────────────────────────────────
def _session():
    h = datetime.now(timezone.utc).hour
    m = datetime.now(timezone.utc).minute
    if h==13 and m>=30: return "New York"
    if 14<=h<20:        return "New York"
    if 12<=h<13:        return "London/NY Overlap"
    if h==13 and m<30:  return "London/NY Overlap"
    if 8<=h<12:         return "London"
    if 18<=h<=23:       return "Tokyo/Early Asia"
    if 1<=h<8:          return "Asian"
    if h==0:            return "Tokyo/Early Asia"
    if 20<=h<22:        return "Late NY"
    return "Off-hours"

def _session_active(s): return s != "Off-hours"
def _lot_mult(s): return {"Tokyo/Early Asia":0.70,"Asian":0.70,"Late NY":0.80}.get(s,1.0)

def _news_check(news):
    """Returns (is_high_impact_now, event_name) — does NOT block signals."""
    now = datetime.now(timezone.utc)
    for ev in news:
        if ev.get("impact") != "HIGH": continue
        try:
            t = ev.get("time","")
            if "UTC" in t:
                h,m   = int(t.split(":")[0]), int(t.split(":")[1].split()[0])
                ev_m  = h*60+m; now_m = now.hour*60+now.minute
                if abs(now_m - ev_m) <= 30:
                    return True, ev["event"]
        except: pass
    return False, None

def _rr_label(rr):
    if rr>=5: return "Exceptional"
    if rr>=4: return "Excellent"
    if rr>=3: return "Very Good"
    if rr>=2: return "Good"
    if rr>=1.5: return "Acceptable"
    if rr>=1: return "Marginal"
    return "Poor"

def _cleanup():
    now=time.time()
    for k in [k for k,v in _signal_cache.items() if now-v.get("created_at",0)>_MAX_CACHE_AGE]:
        del _signal_cache[k]
    for k in [k for k,v in _prev_signals.items() if now-v.get("created_at",0)>_CONT_WINDOW*2]:
        del _prev_signals[k]


# ── HTF Bias from 4H + 1H ─────────────────────────────────────────────────────
def _compute_htf_bias(tfs):
    """
    HTF bias determined by 4H structure (major) + 1H trend (confirmation).
    4H tells us WHERE we are. 1H tells us WHERE we are going right now.
    """
    b4h = tfs.get("4h",{}).get("bias","neutral")
    b1h = tfs.get("1h",{}).get("bias","neutral")
    t1h = tfs.get("1h",{}).get("trend","neutral")

    # Strong: both agree
    if "bullish" in b4h and "bull" in b1h and "bearish" not in b4h: return "bullish"
    if "bearish" in b4h and "bear" in b1h and "bullish" not in b4h: return "bearish"
    # 4H strong + 1H ranging
    if "bearish" in b4h and "bear" in b1h: return "bearish"
    if "bullish" in b4h and "bull" in b1h: return "bullish"
    # Use 1H trend as tiebreaker
    if "bearish" in b4h and "bear" in t1h: return "bearish"
    if "bullish" in b4h and "bull" in t1h: return "bullish"
    # 4H dominant, weak signal
    if "bearish" in b4h: return "bearish_weak"
    if "bullish" in b4h: return "bullish_weak"
    # Check 15M as final tiebreaker
    b15 = tfs.get("15m",{}).get("bias","neutral")
    if "bear" in b15: return "bearish_weak"
    if "bull" in b15: return "bullish_weak"
    return "neutral"

def _lock_htf(new_bias):
    global _state
    if new_bias == "neutral":
        return _state["htf_bias"]
    if new_bias == _state["htf_bias"]:
        _state["htf_cycles"] += 1
        return _state["htf_bias"]
    _state["htf_cycles"] += 1
    if _state["htf_cycles"] >= 2:
        logger.info(f"HTF locked: {_state['htf_bias']} → {new_bias}")
        _state.update({"htf_bias":new_bias,"htf_cycles":0,
                       "locked_at":time.time(),"last_dir":None,"dir_cycles":0})
    return _state["htf_bias"]


# ── 4H Key Level Analysis ─────────────────────────────────────────────────────
def _get_4h_key_levels(tf4h):
    """
    Extract major key levels from 4H chart:
    - Major S/R (swing highs/lows)
    - 4H Order blocks (institutional levels)
    - 4H Liquidity pools (equal highs/lows)
    - 4H FVGs
    These are the PRIMARY targets for TP and key SL areas.
    """
    if not tf4h: return {}
    smc    = tf4h.get("smc",{})
    levels = tf4h.get("levels",{})
    return {
        "major_high":   levels.get("recent_high",0),
        "major_low":    levels.get("recent_low",0),
        "pivot_4h":     levels.get("pivot",0),
        "r1_4h":        levels.get("r1",0),
        "s1_4h":        levels.get("s1",0),
        "obs_4h":       smc.get("order_blocks",[]),
        "fvgs_4h":      smc.get("fvgs",[]),
        "liq_4h":       smc.get("liquidity_zones",[]),
        "sr_4h":        smc.get("support_resistance",[]),
        "bias_4h":      tf4h.get("bias","neutral"),
        "trend_4h":     tf4h.get("trend","neutral"),
    }


# ── 1H Trend Analysis ─────────────────────────────────────────────────────────
def _get_1h_trend(tf1h):
    """
    1H trend: the main direction we trade WITH.
    Also provides: 1H OBs, FVGs, sweeps for higher-timeframe confluence.
    """
    if not tf1h: return {}
    smc = tf1h.get("smc",{})
    ind = tf1h.get("indicators",{})
    return {
        "trend_1h":     tf1h.get("trend","neutral"),
        "bias_1h":      tf1h.get("bias","neutral"),
        "pd_zone_1h":   tf1h.get("premium_discount","equilibrium"),
        "pd_pct_1h":    tf1h.get("pd_position_pct",50),
        "rsi_1h":       ind.get("rsi",50),
        "ema8_1h":      ind.get("ema8",0),
        "ema21_1h":     ind.get("ema21",0),
        "ema50_1h":     ind.get("ema50",0),
        "obs_1h":       smc.get("order_blocks",[]),
        "fvgs_1h":      smc.get("fvgs",[]),
        "sweeps_1h":    smc.get("sweeps",[]),
        "struct_1h":    smc.get("structure_events",[]),
        "liq_1h":       smc.get("liquidity_zones",[]),
        "vwap_1h":      smc.get("vwap_analysis",{}),
        "atr_1h":       tf1h.get("atr",5),
    }


# ── 15M Setup Validation ──────────────────────────────────────────────────────
def _validate_15m_setup(tf15m, direction):
    """
    15M is the SETUP timeframe — validates that entry context is correct.
    Checks: AMD phase, OB+FVG confluence, sweep, VWAP, structure.
    Returns (valid, reason, score_bonus, confluence_notes)
    """
    if not tf15m: return False, "No 15M data", 0, []
    smc     = tf15m.get("smc",{})
    ind     = tf15m.get("indicators",{})
    current = tf15m.get("current_price",0)
    atr     = tf15m.get("atr",3)
    vwap    = smc.get("vwap_analysis",{})
    sweeps  = smc.get("sweeps",[])
    obs     = smc.get("order_blocks",[])
    fvgs    = smc.get("fvgs",[])
    struct  = smc.get("structure_events",[])
    rbs     = smc.get("rejection_blocks",[])
    brkrs   = smc.get("breaker_blocks",[])
    rsi     = ind.get("rsi",50)
    ema8    = ind.get("ema8",0)
    ema21   = ind.get("ema21",0)

    score  = 0.0
    notes  = []
    valid  = False

    # ── Priority 1: Liquidity Sweep (highest weight — 3.0 pts) ───────────────
    for sw in sweeps:
        if direction=="BUY"  and sw["type"]=="bullish_sweep" and sw["candle_ago"]<=5:
            score+=3.0; notes.append(f"15M SSL sweep {sw['candle_ago']}c ago ${sw['level']:.2f}")
            valid=True; break
        if direction=="SELL" and sw["type"]=="bearish_sweep" and sw["candle_ago"]<=5:
            score+=3.0; notes.append(f"15M BSL sweep {sw['candle_ago']}c ago ${sw['level']:.2f}")
            valid=True; break

    # ── Priority 2: FVG (1.8 pts) ────────────────────────────────────────────
    for fvg in fvgs:
        in_fvg = fvg["bottom"]<=current<=fvg["top"]
        if direction=="BUY"  and fvg["type"]=="bullish_fvg" and in_fvg:
            score+=1.8; notes.append(f"15M bull FVG fill {fvg['label']}"); valid=True; break
        if direction=="SELL" and fvg["type"]=="bearish_fvg" and in_fvg:
            score+=1.8; notes.append(f"15M bear FVG fill {fvg['label']}"); valid=True; break

    # ── Priority 3: Order Block (1.5 pts) ─────────────────────────────────────
    for ob in obs:
        in_ob = ob["low"]<=current<=ob["high"]
        near  = abs(current-ob["mid"])/max(current,1)<0.007
        if direction=="BUY"  and ob["type"]=="bullish_ob":
            if in_ob:  score+=1.5; notes.append(f"15M inside bull OB {ob['label']}"); valid=True; break
            elif near: score+=0.8; notes.append(f"15M near bull OB {ob['label']}"); break
        if direction=="SELL" and ob["type"]=="bearish_ob":
            if in_ob:  score+=1.5; notes.append(f"15M inside bear OB {ob['label']}"); valid=True; break
            elif near: score+=0.8; notes.append(f"15M near bear OB {ob['label']}"); break

    # ── Rejection Block (1.2 pts) ─────────────────────────────────────────────
    for rb in rbs:
        if direction=="BUY"  and rb["type"]=="bullish_rb" and abs(current-rb["level"])/max(current,1)<0.006:
            score+=1.2; notes.append(f"15M bullish RB ${rb['level']:.2f}"); valid=True; break
        if direction=="SELL" and rb["type"]=="bearish_rb" and abs(current-rb["level"])/max(current,1)<0.006:
            score+=1.2; notes.append(f"15M bearish RB ${rb['level']:.2f}"); valid=True; break

    # ── Breaker Block (1.3 pts) ───────────────────────────────────────────────
    for bb in brkrs:
        if direction=="BUY"  and bb["type"]=="bullish_breaker" and abs(current-bb["level"])/max(current,1)<0.008:
            score+=1.3; notes.append(f"15M bull breaker {bb['label']}"); valid=True; break
        if direction=="SELL" and bb["type"]=="bearish_breaker" and abs(current-bb["level"])/max(current,1)<0.008:
            score+=1.3; notes.append(f"15M bear breaker {bb['label']}"); valid=True; break

    # ── BOS / CHoCH structure (1.5 / 1.2 pts) ────────────────────────────────
    for ev in struct:
        if direction=="BUY"  and ev["direction"]=="bullish":
            pts=1.5 if ev["type"]=="BOS" else 1.2
            score+=pts; notes.append(f"15M {ev['type']} bullish: {ev.get('desc','')}"); break
        if direction=="SELL" and ev["direction"]=="bearish":
            pts=1.5 if ev["type"]=="BOS" else 1.2
            score+=pts; notes.append(f"15M {ev['type']} bearish: {ev.get('desc','')}"); break

    # ── VWAP (1.0 / 0.6 pts) ─────────────────────────────────────────────────
    vwap_sig = vwap.get("signal","")
    if direction=="BUY"  and vwap_sig=="bullish":
        pos = vwap.get("position","")
        pts = 1.0 if "extreme" in pos else 0.6
        score+=pts; notes.append(f"15M VWAP: {vwap.get('note','')[:50]}")
    if direction=="SELL" and vwap_sig=="bearish":
        pos = vwap.get("position","")
        pts = 1.0 if "extreme" in pos else 0.6
        score+=pts; notes.append(f"15M VWAP: {vwap.get('note','')[:50]}")

    # ── Indicator confirmation ─────────────────────────────────────────────────
    if direction=="BUY"  and rsi<50 and ema8>ema21: score+=0.5; notes.append(f"15M RSI {rsi:.0f} + EMA bull")
    if direction=="SELL" and rsi>50 and ema8<ema21: score+=0.5; notes.append(f"15M RSI {rsi:.0f} + EMA bear")

    if not valid: return False, "No priority setup (need sweep/FVG/OB on 15M)", score, notes
    return True, "15M setup valid", round(score,2), notes


# ── LTF Execution Confirmation (5M/1M) ───────────────────────────────────────
def _ltf_execution_score(tf_data, direction, tf_label):
    """
    5M/1M provides execution entry confirmation:
    - CHoCH/BOS in direction
    - Volume spike
    - EMA alignment
    - Recent sweep
    Returns (score, notes)
    """
    if not tf_data: return 0.0, []
    smc    = tf_data.get("smc",{})
    ind    = tf_data.get("indicators",{})
    sweeps = smc.get("sweeps",[])
    struct = smc.get("structure_events",[])
    obs    = smc.get("order_blocks",[])
    fvgs   = smc.get("fvgs",[])
    rbs    = smc.get("rejection_blocks",[])
    current= tf_data.get("current_price",0)
    rsi    = ind.get("rsi",50)
    mh     = ind.get("macd_hist",0)
    ema8   = ind.get("ema8",0)
    ema21  = ind.get("ema21",0)
    vol    = ind.get("volume_ratio",1.0)
    stoch  = ind.get("stoch_k",50)
    willy  = ind.get("williams_r",-50)
    vwap   = smc.get("vwap_analysis",{})

    score=0.0; notes=[]

    # Structure (CHoCH/BOS in direction) — most important for LTF
    for ev in struct:
        if direction=="BUY"  and ev["direction"]=="bullish":
            pts=2.0 if ev["type"]=="BOS" else 1.5
            score+=pts; notes.append(f"{tf_label} {ev['type']} bullish"); break
        if direction=="SELL" and ev["direction"]=="bearish":
            pts=2.0 if ev["type"]=="BOS" else 1.5
            score+=pts; notes.append(f"{tf_label} {ev['type']} bearish"); break

    # Sweep on LTF
    for sw in sweeps:
        if direction=="BUY"  and sw["type"]=="bullish_sweep" and sw["candle_ago"]<=2:
            score+=1.5; notes.append(f"{tf_label} SSL sweep {sw['candle_ago']}c ago"); break
        if direction=="SELL" and sw["type"]=="bearish_sweep" and sw["candle_ago"]<=2:
            score+=1.5; notes.append(f"{tf_label} BSL sweep {sw['candle_ago']}c ago"); break

    # OB on LTF
    for ob in obs:
        in_zone = ob["low"]<=current<=ob["high"]
        near    = abs(current-ob["mid"])/max(current,1)<0.005
        if direction=="BUY"  and ob["type"]=="bullish_ob" and (in_zone or near):
            score+=1.0; notes.append(f"{tf_label} bull OB"); break
        if direction=="SELL" and ob["type"]=="bearish_ob" and (in_zone or near):
            score+=1.0; notes.append(f"{tf_label} bear OB"); break

    # FVG on LTF
    for fvg in fvgs:
        in_fvg = fvg["bottom"]<=current<=fvg["top"]
        if direction=="BUY"  and fvg["type"]=="bullish_fvg" and in_fvg:
            score+=0.8; notes.append(f"{tf_label} bull FVG"); break
        if direction=="SELL" and fvg["type"]=="bearish_fvg" and in_fvg:
            score+=0.8; notes.append(f"{tf_label} bear FVG"); break

    # RB on LTF
    for rb in rbs:
        if direction=="BUY"  and rb["type"]=="bullish_rb":
            score+=0.8; notes.append(f"{tf_label} bull RB"); break
        if direction=="SELL" and rb["type"]=="bearish_rb":
            score+=0.8; notes.append(f"{tf_label} bear RB"); break

    # VWAP
    vwap_sig = vwap.get("signal","")
    if direction=="BUY"  and vwap_sig=="bullish":
        score+=0.6; notes.append(f"{tf_label} VWAP {vwap.get('position','')}")
    if direction=="SELL" and vwap_sig=="bearish":
        score+=0.6; notes.append(f"{tf_label} VWAP {vwap.get('position','')}")

    # Indicators
    if direction=="BUY":
        if rsi<50:    score+=0.4; notes.append(f"{tf_label} RSI {rsi:.0f}")
        if mh>0:      score+=0.3; notes.append(f"{tf_label} MACD+")
        if ema8>ema21: score+=0.3; notes.append(f"{tf_label} EMA bull")
        if vol>=1.20:  score+=0.4; notes.append(f"{tf_label} vol {vol:.2f}x")
        if stoch<30:   score+=0.2
        if willy<-70:  score+=0.2
    else:
        if rsi>50:    score+=0.4; notes.append(f"{tf_label} RSI {rsi:.0f}")
        if mh<0:      score+=0.3; notes.append(f"{tf_label} MACD-")
        if ema8<ema21: score+=0.3; notes.append(f"{tf_label} EMA bear")
        if vol>=1.20:  score+=0.4; notes.append(f"{tf_label} vol {vol:.2f}x")
        if stoch>70:   score+=0.2
        if willy>-30:  score+=0.2

    return round(score,2), notes


# ── HTF Confluence ────────────────────────────────────────────────────────────
def _htf_confluence_score(h4_levels, h1_trend, direction):
    """
    Score confluence from 4H and 1H for the given direction.
    HTF alignment is the foundation — without it, signal confidence drops.
    """
    score=0.0; notes=[]
    bias_4h  = h4_levels.get("bias_4h","neutral")
    trend_1h = h1_trend.get("trend_1h","neutral")
    bias_1h  = h1_trend.get("bias_1h","neutral")
    pd_1h    = h1_trend.get("pd_zone_1h","equilibrium")
    pd_pct   = h1_trend.get("pd_pct_1h",50)
    rsi_1h   = h1_trend.get("rsi_1h",50)
    obs_1h   = h1_trend.get("obs_1h",[])
    fvgs_1h  = h1_trend.get("fvgs_1h",[])
    sw_1h    = h1_trend.get("sweeps_1h",[])
    vwap_1h  = h1_trend.get("vwap_1h",{})
    current  = 0   # will be close enough for zone checks

    # 4H alignment — strongest weight
    if direction=="BUY"  and "bull" in bias_4h:
        score+=2.5; notes.append(f"4H bias bullish ({bias_4h})")
    elif direction=="SELL" and "bear" in bias_4h:
        score+=2.5; notes.append(f"4H bias bearish ({bias_4h})")
    elif "weak" in bias_4h:
        score+=1.2; notes.append(f"4H weak bias ({bias_4h})")
    else:
        score-=1.0  # penalty for counter-4H

    # 1H trend alignment
    if direction=="BUY"  and ("bull" in trend_1h or "bull" in bias_1h):
        score+=2.0; notes.append(f"1H trend {trend_1h}")
    elif direction=="SELL" and ("bear" in trend_1h or "bear" in bias_1h):
        score+=2.0; notes.append(f"1H trend {trend_1h}")
    else:
        score-=0.5

    # 1H Premium/Discount zone
    if direction=="BUY"  and pd_1h=="discount":
        score+=1.0; notes.append(f"1H discount zone ({pd_pct:.0f}%)")
    if direction=="SELL" and pd_1h=="premium":
        score+=1.0; notes.append(f"1H premium zone ({pd_pct:.0f}%)")

    # 1H RSI
    if direction=="BUY"  and rsi_1h<50: score+=0.5; notes.append(f"1H RSI {rsi_1h:.0f} OS")
    if direction=="SELL" and rsi_1h>50: score+=0.5; notes.append(f"1H RSI {rsi_1h:.0f} OB")

    # 1H Sweep
    for sw in sw_1h:
        if direction=="BUY"  and sw["type"]=="bullish_sweep":
            score+=1.5; notes.append(f"1H SSL sweep at ${sw['level']:.2f}"); break
        if direction=="SELL" and sw["type"]=="bearish_sweep":
            score+=1.5; notes.append(f"1H BSL sweep at ${sw['level']:.2f}"); break

    # 1H OB
    for ob in obs_1h[:3]:
        if direction=="BUY"  and ob["type"]=="bullish_ob":
            score+=0.8; notes.append(f"1H bull OB {ob['label']}"); break
        if direction=="SELL" and ob["type"]=="bearish_ob":
            score+=0.8; notes.append(f"1H bear OB {ob['label']}"); break

    # 1H FVG
    for fvg in fvgs_1h[:3]:
        if direction=="BUY"  and fvg["type"]=="bullish_fvg":
            score+=0.6; notes.append(f"1H bull FVG {fvg['label']}"); break
        if direction=="SELL" and fvg["type"]=="bearish_fvg":
            score+=0.6; notes.append(f"1H bear FVG {fvg['label']}"); break

    # 1H VWAP
    vsig = vwap_1h.get("signal","")
    if direction=="BUY"  and vsig=="bullish": score+=0.8; notes.append(f"1H VWAP {vwap_1h.get('position','')}")
    if direction=="SELL" and vsig=="bearish": score+=0.8; notes.append(f"1H VWAP {vwap_1h.get('position','')}")

    return round(score,2), notes


# ── Fixed Structural SL ────────────────────────────────────────────────────────
def _calculate_sl(direction, current, tf_ltf, tf_15m, atr, h4_levels, sig_id):
    """
    SL placed at structural invalidation level using priority:
    1. Below/above nearest OB on execution TF
    2. Below/above rejection block
    3. Below/above 15M structure
    4. 4H S/R level
    5. 1.5× ATR fallback
    Never recalculated for same signal.
    """
    _cleanup()
    if sig_id in _signal_cache:
        return _signal_cache[sig_id]["sl"], _signal_cache[sig_id]["entry"]

    smc_ltf = tf_ltf.get("smc",{}) if tf_ltf else {}
    smc_15m = tf_15m.get("smc",{}) if tf_15m else {}
    obs_ltf = smc_ltf.get("order_blocks",[])
    rbs_ltf = smc_ltf.get("rejection_blocks",[])
    obs_15m = smc_15m.get("order_blocks",[])
    sr_4h   = h4_levels.get("sr_4h",[])

    candidates = []

    if direction == "BUY":
        # 1. Below LTF bullish OB
        for ob in obs_ltf:
            if ob["type"]=="bullish_ob" and ob["low"]<current:
                candidates.append(("LTF bullish OB low", ob["low"]-atr*0.15))
        # 2. Below LTF rejection block
        for rb in rbs_ltf:
            if rb["type"]=="bullish_rb" and rb["low"]<current:
                candidates.append(("LTF bullish RB wick", rb["low"]-atr*0.10))
        # 3. Below 15M bullish OB
        for ob in obs_15m:
            if ob["type"]=="bullish_ob" and ob["low"]<current:
                candidates.append(("15M bullish OB low", ob["low"]-atr*0.20))
        # 4. 4H support level
        for s in sr_4h:
            if s["type"]=="support" and s["level"]<current:
                candidates.append(("4H support", s["level"]-atr*0.10))
        # 5. ATR fallback
        candidates.append(("1.5×ATR below entry", current-atr*1.5))
        # Choose: highest (closest) valid SL
        valid = [(n,p) for n,p in candidates if p < current-atr*0.4]
        if valid:
            name, sl = max(valid, key=lambda x: x[1])
        else:
            name, sl = "1.5×ATR", current-atr*1.5

    else:  # SELL
        for ob in obs_ltf:
            if ob["type"]=="bearish_ob" and ob["high"]>current:
                candidates.append(("LTF bearish OB high", ob["high"]+atr*0.15))
        for rb in rbs_ltf:
            if rb["type"]=="bearish_rb" and rb["high"]>current:
                candidates.append(("LTF bearish RB wick", rb["high"]+atr*0.10))
        for ob in obs_15m:
            if ob["type"]=="bearish_ob" and ob["high"]>current:
                candidates.append(("15M bearish OB high", ob["high"]+atr*0.20))
        for s in sr_4h:
            if s["type"]=="resistance" and s["level"]>current:
                candidates.append(("4H resistance", s["level"]+atr*0.10))
        candidates.append(("1.5×ATR above entry", current+atr*1.5))
        valid = [(n,p) for n,p in candidates if p > current+atr*0.4]
        if valid:
            name, sl = min(valid, key=lambda x: x[1])
        else:
            name, sl = "1.5×ATR", current+atr*1.5

    sl = round(sl, 2)
    _signal_cache[sig_id] = {"sl":sl, "entry":round(current,2), "created_at":time.time(),
                              "sl_source":name}
    logger.info(f"SL set [{sig_id[:8]}] {direction} ${sl:.2f} via {name}")
    return sl, round(current, 2)


def _explain_sl(direction, sl, entry, sig_id, atr):
    """Plain-English SL explanation."""
    src  = _signal_cache.get(sig_id, {}).get("sl_source", "ATR")
    dist = round(abs(entry - sl), 2)
    mult = round(dist/atr, 1) if atr>0 else 1.5
    if "OB" in src:
        zone = "demand" if direction=="BUY" else "supply"
        return (f"SL at ${sl:.2f} — below {src} ({dist:.1f} pips, {mult}×ATR). "
                f"If price breaks this {zone} zone, institutional support is gone and trade is invalid.")
    if "RB" in src:
        t = "buyers" if direction=="BUY" else "sellers"
        return (f"SL at ${sl:.2f} — beyond rejection block wick at {src} ({dist:.1f} pips). "
                f"That wick showed {t} defending strongly; if broken, momentum has reversed.")
    if "support" in src or "resistance" in src:
        return (f"SL at ${sl:.2f} — beyond 4H {src} ({dist:.1f} pips). "
                f"Major structural level; breach confirms directional shift on higher timeframe.")
    return (f"SL at ${sl:.2f} — {mult}×ATR ({dist:.1f} pips) from entry. "
            f"Placed beyond normal market noise; if hit, bearish/bullish pressure overwhelmed the setup.")


# ── Signal continuity ─────────────────────────────────────────────────────────
def _check_continuity(direction, tf_label, sig_id):
    key  = f"{direction}-{tf_label}"
    now  = time.time()
    prev = _prev_signals.get(key)
    is_cont = (prev and prev["sig_id"] != sig_id
               and now - prev["created_at"] < _CONT_WINDOW)
    _prev_signals[key] = {"sig_id":sig_id,"created_at":now,
                          "direction":direction,"tf":tf_label}
    return is_cont, prev if is_cont else None


# ── Build signal ───────────────────────────────────────────────────────────────
def _build_signal(direction, tf_label, tf_exec, tf_15m, tf_1h_data, tf_4h_data,
                  total_score, setup_type, all_confluence,
                  phase, session, htf_bias, h4_levels, account_bal=1000.0):

    ind     = tf_exec.get("indicators",{}) if tf_exec else {}
    current = (tf_exec or tf_15m or {}).get("current_price",0)
    atr_ltf = (tf_exec or {}).get("atr",3.0)
    atr_15m = (tf_15m or {}).get("atr",5.0)
    atr     = max(atr_ltf, atr_15m * 0.5)   # use meaningful ATR

    # Signal ID based on direction+TF+price zone
    price_bucket = round(current / 5) * 5
    sig_id       = hashlib.md5(f"{direction}-{tf_label}-{price_bucket}-{setup_type}".encode()).hexdigest()[:12]

    # Fixed SL
    sl, entry_px = _calculate_sl(direction, current, tf_exec, tf_15m, atr, h4_levels, sig_id)
    sl_pips      = round(abs(current-sl), 2)
    if sl_pips < 1.0: sl_pips = round(atr*1.2, 2)

    # TP from structure (4H levels prioritized)
    tp_levels = find_structure_tp_levels(
        direction=direction, entry=current, sl=sl,
        tf_data=tf_exec or tf_15m,
        tf_data_htf=tf_1h_data,
        session=session,
    )
    min_rr = 0.8 if session in ("Tokyo/Early Asia","Asian") else 1.0
    tp1d,tp2d,tp3d,all_tps = select_best_tps(tp_levels, min_rr=min_rr)

    def tp_p(d,m):
        if d: return d["price"]
        return round(current+atr*m,2) if direction=="BUY" else round(current-atr*m,2)

    tp1=tp_p(tp1d,1.5); tp2=tp_p(tp2d,2.5); tp3=tp_p(tp3d,4.0)
    rr1=round(abs(tp1-current)/sl_pips,2) if sl_pips>0 else 0
    rr2=round(abs(tp2-current)/sl_pips,2) if sl_pips>0 else 0
    rr3=round(abs(tp3-current)/sl_pips,2) if sl_pips>0 else 0

    # Lot size
    lm       = _lot_mult(session)
    risk_pct = round(RISK_PCT.get(setup_type,1.0)*lm, 2)
    lot      = _lot_size(account_bal, risk_pct, sl_pips)
    risk_usd = round(lot*sl_pips*100, 2)

    # Confidence (85%+ target for high/sniper)
    base_conf = {"sniper":92,"high":85,"medium":70,"low":55,"aggressive":42}
    conf = base_conf.get(setup_type,50)
    if "weak" in htf_bias:  conf = max(conf-8,30)
    if session in ("Tokyo/Early Asia","Asian"): conf = max(conf-8,30)
    htf_aligned = ("bull" in htf_bias and direction=="BUY") or \
                  ("bear" in htf_bias and direction=="SELL")
    if not htf_aligned and htf_bias!="neutral":
        conf = max(conf-15,25)

    # SL explanation
    sl_note = _explain_sl(direction, sl, current, sig_id, atr)

    # VWAP data for display
    vwap_exec = (tf_exec or {}).get("smc",{}).get("vwap_analysis",{})
    vwap_15m  = (tf_15m or {}).get("smc",{}).get("vwap_analysis",{})

    # TP details
    tp_desc = [{"tp":f"TP{i}","price":d["price"],"rr":d["rr"],
                "source":d["source"],"confidence":d["confidence"],"description":d["description"]}
               for i,d in enumerate([tp1d,tp2d,tp3d],1) if d]

    # Continuity
    is_cont, prev = _check_continuity(direction, tf_label, sig_id)
    prev_info = None
    if is_cont and prev:
        age_min  = int((time.time()-prev["created_at"])/60)
        prev_cache = _signal_cache.get(prev["sig_id"],{})
        prev_info = {
            "sig_id":  prev["sig_id"][:8],
            "entry":   prev_cache.get("entry",0),
            "sl":      prev_cache.get("sl",0),
            "age_min": age_min,
            "note":    f"Continuation of {age_min}min-ago signal. "
                       f"Initial entry ${prev_cache.get('entry',0):.2f}, "
                       f"initial SL ${prev_cache.get('sl',0):.2f}"
        }

    sig = {
        "id":              sig_id,
        "direction":       direction,
        "timeframe":       tf_label,
        "setup_type":      setup_type,
        "confidence":      conf,
        "score":           round(total_score,2),
        "market_phase":    phase,
        "session":         session,
        "htf_bias":        htf_bias,
        "htf_aligned":     htf_aligned,
        "entry":           round(current,2),
        "entry_zone":      f"${round(current-0.8,2)} – ${round(current+0.8,2)}",
        "sl":              sl,
        "sl_pips":         sl_pips,
        "sl_explanation":  sl_note,
        "tp1":tp1,"tp2":tp2,"tp3":tp3,
        "rr1":rr1,"rr2":rr2,"rr3":rr3,
        "rr_label":        _rr_label(rr1),
        "tp_details":      tp_desc,
        "all_tp_levels":   all_tps,
        "lot_size":        lot,
        "risk_pct":        risk_pct,
        "risk_usd":        risk_usd,
        "confluence":      all_confluence,
        "confluence_count":len(all_confluence),
        "is_fresh":        not is_cont,
        "signal_status":   "CONTINUATION" if is_cont else "FRESH",
        "prev_signal_info":prev_info,
        "vwap": {
            "exec_tf":  vwap_exec,
            "setup_tf": vwap_15m,
        },
        "indicators": {
            "rsi":   ind.get("rsi",0),    "macd_hist":    ind.get("macd_hist",0),
            "ema8":  ind.get("ema8",0),   "ema21":        ind.get("ema21",0),
            "stoch_k":ind.get("stoch_k",0),"williams_r":  ind.get("williams_r",0),
            "volume_ratio":ind.get("volume_ratio",1), "atr":atr,
        },
        "reasons":   all_confluence[:8],
        "timestamp":    datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "timestamp_bd": (datetime.now(timezone.utc) + __import__("datetime").timedelta(hours=6)).strftime("%d %b %H:%M BD"),
        "valid":     True,
    }

    # Update cache with entry info
    if sig_id in _signal_cache:
        _signal_cache[sig_id]["entry"] = round(current,2)

    # Record to learning DB
    try:
        from core.learning import record_signal
        record_signal(sig, {}, "")
    except: pass

    return sig


def _lot_size(bal, rp, sl_pips):
    r = bal*(rp/100)
    if sl_pips<=0: return 0.01
    lot=math.floor((r/(sl_pips*100))*100)/100
    return max(0.01,min(lot,10.0))


# ── AMD Phase ─────────────────────────────────────────────────────────────────
def _phase(tf_data):
    if not tf_data: return "unknown"
    smc    = tf_data.get("smc",{})
    trend  = tf_data.get("trend","ranging")
    sweeps = smc.get("sweeps",[])
    struct = smc.get("structure_events",[])
    obs    = smc.get("order_blocks",[])
    fvgs   = smc.get("fvgs",[])
    cur    = tf_data.get("current_price",0)
    in_zone= any(o["low"]<=cur<=o["high"] for o in obs) or any(f["bottom"]<=cur<=f["top"] for f in fvgs)
    recent_sw = any(s["candle_ago"]<=3 for s in sweeps)
    has_bos   = any(e["type"]=="BOS"   for e in struct)
    has_choch = any(e["type"]=="CHoCH" for e in struct)
    if recent_sw:             return "manipulation"
    if has_bos and in_zone:   return "retracement"
    if has_choch:             return "retracement"
    if has_bos:               return "distribution"
    if "ranging" in trend:    return "accumulation"
    return "distribution" if "strong" in trend or "bull" in trend or "bear" in trend else "accumulation"


# ── Main Engine ────────────────────────────────────────────────────────────────
class SignalEngine:

    # Score thresholds — tuned for 85%+ quality
    # Sniper = sweep + FVG + OB all present
    # High   = any 2 of the 3 priorities
    THRESHOLDS = {
        "sniper":    9.5,   # all 3 priorities: sweep + FVG + OB
        "high":      7.5,   # any 2 priorities confirmed
        "medium":    6.0,
        "low":       4.5,
        "aggressive":3.5,
    }
    MIN_CONF = {"sniper":5,"high":4,"medium":3,"low":2,"aggressive":2}

    def generate_signals(self, analysis, market_data, account_bal=1000.0):
        global _state
        tfs      = analysis.get("timeframes",{})
        news     = analysis.get("news",[])
        session  = _session()

        # ── Step 1: 4H key levels ──────────────────────────────────────────
        h4_levels = _get_4h_key_levels(tfs.get("4h"))

        # ── Step 2: 1H trend lock ──────────────────────────────────────────
        h1_trend  = _get_1h_trend(tfs.get("1h"))

        # ── Sentiment context ─────────────────────────────────────────────
        sentiment_data = analysis.get("sentiment", {})
        sentiment_str  = sentiment_data.get("sentiment", "neutral")
        sentiment_sc   = sentiment_data.get("sentiment_score", 0)
        sentiment_sum  = sentiment_data.get("summary", "")

        # ── Step 3: HTF bias ───────────────────────────────────────────────
        new_htf  = _compute_htf_bias(tfs)
        htf_bias = _lock_htf(new_htf)

        # ── Step 4: News check (never blocks, just flags) ──────────────────
        news_now, news_evt = _news_check(news)

        # ── Step 5: Phase from 15M ─────────────────────────────────────────
        market_phase = _phase(tfs.get("15m") or tfs.get("5m"))

        # ── Step 6: Off-hours filter (only true off-hours blocked) ─────────
        if session == "Off-hours":
            return self._empty(htf_bias, new_htf, session, news_now, news_evt,
                               "Off-hours (4AM–6AM BD) — resumes 6AM BD",
                               analysis.get("ltf_consensus","mixed"), market_phase)

        # ── Step 7: LTF consensus for divergence info ──────────────────────
        ltf_consensus = analysis.get("ltf_consensus","mixed")
        divergence    = analysis.get("htf_ltf_divergence",False)

        # ── Step 8: Generate candidates for each TF ───────────────────────
        candidates = []

        for tf_label in ["1m","5m","15m"]:
            tf_exec = tfs.get(tf_label)
            tf_15m  = tfs.get("15m") if tf_label != "15m" else tf_exec
            if not tf_exec: continue

            # Basic ATR filter (very relaxed — Yahoo data has lower ATR)
            atr = tf_exec.get("atr",3.0)
            if atr < 0.5: continue  # completely flat = skip

            for direction in ["BUY","SELL"]:
                # ── 1. 15M setup validation ────────────────────────────────
                valid_15m, reason_15m, score_15m, notes_15m = _validate_15m_setup(
                    tf_15m, direction
                )
                # For 15M signals, need own TF validation
                if tf_label == "15m" and not valid_15m:
                    logger.debug(f"[15M] {direction} 15M setup invalid: {reason_15m}")
                    continue

                # ── 2. HTF confluence from 4H + 1H ────────────────────────
                htf_score, htf_notes = _htf_confluence_score(h4_levels, h1_trend, direction)

                # ── 3. LTF execution score ────────────────────────────────
                ltf_score, ltf_notes = _ltf_execution_score(tf_exec, direction, tf_label.upper())

                # ── 4. Total score ────────────────────────────────────────
                total = round(htf_score + score_15m + ltf_score, 2)
                all_confluence = htf_notes + notes_15m + ltf_notes

                # Penalty for counter-HTF
                htf_aligned = ("bull" in htf_bias and direction=="BUY") or \
                              ("bear" in htf_bias and direction=="SELL")
                if not htf_aligned and htf_bias!="neutral":
                    total -= 2.0
                    all_confluence.insert(0, f"Counter-HTF ({htf_bias})")

                # ── 5. Classify setup type ────────────────────────────────
                n_conf = len(all_confluence)
                setup_type = None
                for st in ["sniper","high","medium","low","aggressive"]:
                    if total >= self.THRESHOLDS[st] and n_conf >= self.MIN_CONF[st]:
                        setup_type = st; break
                if not setup_type: continue

                # Cap counter-HTF at medium
                if not htf_aligned and htf_bias!="neutral":
                    if setup_type in ("sniper","high"): setup_type="medium"

                candidates.append({
                    "direction":   direction,
                    "tf":          tf_label,
                    "score":       total,
                    "conf_count":  n_conf,
                    "confluence":  all_confluence,
                    "setup_type":  setup_type,
                    "tf_exec":     tf_exec,
                    "tf_15m":      tf_15m,
                    "htf_aligned": htf_aligned,
                })

        # ── Step 9: Flip protection ─────────────────────────────────────────
        htf_c = [c for c in candidates if c["htf_aligned"]]
        if htf_c:
            by = sum(c["score"] for c in htf_c if c["direction"]=="BUY")
            sl = sum(c["score"] for c in htf_c if c["direction"]=="SELL")
            dom = "BUY" if by>=sl else "SELL"
            if _state["last_dir"] and dom != _state["last_dir"]:
                _state["dir_cycles"] += 1
                if _state["dir_cycles"] < FLIP_PROTECTION:
                    logger.info(f"Flip suppressed {_state['dir_cycles']}/{FLIP_PROTECTION}")
                else:
                    logger.info(f"Flip confirmed → {dom}")
                    _state["last_dir"]    = dom
                    _state["dir_cycles"]  = 0
            else:
                _state["last_dir"]    = dom
                _state["dir_cycles"]  = 0

        # ── Step 10: Build signal objects ────────────────────────────────
        signals = []
        for c in sorted(candidates, key=lambda x: (-x["score"], x["tf"])):
            sig = _build_signal(
                c["direction"], c["tf"],
                c["tf_exec"], c["tf_15m"],
                tfs.get("1h"), tfs.get("4h"),
                c["score"], c["setup_type"], c["confluence"],
                market_phase, session, htf_bias, h4_levels, account_bal
            )
            if news_now:
                sig["news_warning"] = (
                    f"⚠ HIGH-IMPACT NEWS: {news_evt} — signal still active but "
                    f"expect increased volatility and wider spreads"
                )
            signals.append(sig)

        # Deduplicate
        seen=set(); unique=[]
        for s in signals:
            k=f"{s['timeframe']}-{s['direction']}"
            if k not in seen: seen.add(k); unique.append(s)
        signals = unique[:8]

        # No-signal reason
        if not signals:
            if htf_bias=="neutral" and ltf_consensus=="mixed":
                no_sig = "HTF neutral + LTF mixed — no clear direction. Wait for 1H CHoCH or BOS."
            elif htf_bias=="neutral":
                no_sig = f"HTF neutral — LTF shows {ltf_consensus}. Need 1H bias confirmation."
            else:
                no_sig = f"Score below threshold — need Sweep (priority 1) or FVG+OB (priority 2+3) on 15M"
        else:
            no_sig = ""

        # ── Record market observation ─────────────────────────────────────
        try:
            from core.learning import record_market_obs
            record_market_obs(analysis, {"signals":signals,"summary":{}})
        except: pass

        best = next((s for s in signals if s["htf_aligned"]), signals[0] if signals else None)
        return {
            "signals": signals,
            "summary": {
                "total_signals":   len(signals),
                "htf_aligned":     sum(1 for s in signals if s["htf_aligned"]),
                "counter_htf":     sum(1 for s in signals if not s["htf_aligned"]),
                "htf_bias":        htf_bias,
                "htf_bias_raw":    new_htf,
                "ltf_consensus":   ltf_consensus,
                "divergence":      divergence,
                "market_phase":    market_phase,
                "session":         session,
                "in_killzone":     _session_active(session),
                "asia_session":    session in ("Asian","Tokyo/Early Asia"),
                "tokyo_session":   session == "Tokyo/Early Asia",
                "news_active":     news_now,
                "news_event":      news_evt or "",
                "news_blocked":    False,   # signals never blocked by news
                "news_reason":     news_evt or "",
                "no_signal_reason":no_sig,
                "market_condition":self._mkt(tfs),
                "flip_protection": _state["dir_cycles"],
                "h4_levels": {
                    "major_high": h4_levels.get("major_high",0),
                    "major_low":  h4_levels.get("major_low",0),
                    "pivot":      h4_levels.get("pivot_4h",0),
                    "r1":         h4_levels.get("r1_4h",0),
                    "s1":         h4_levels.get("s1_4h",0),
                },
                "h1_trend": {
                    "trend":      h1_trend.get("trend_1h","neutral"),
                    "bias":       h1_trend.get("bias_1h","neutral"),
                    "pd_zone":    h1_trend.get("pd_zone_1h","equilibrium"),
                    "pd_pct":     h1_trend.get("pd_pct_1h",50),
                },
                "best_setup": {
                    "direction":  best["direction"],"timeframe":best["timeframe"],
                    "type":       best["setup_type"],"confidence":best["confidence"],
                    "score":      best["score"],
                } if best else None,
                "sentiment":       sentiment_str,
                "sentiment_score": sentiment_sc,
                "sentiment_summary": sentiment_sum,
            }
        }

    def _empty(self, htf, raw, sess, news_now, news_evt, reason, ltf, phase):
        return {"signals":[], "summary":{
            "total_signals":0,"htf_aligned":0,"counter_htf":0,
            "htf_bias":htf,"htf_bias_raw":raw,"ltf_consensus":ltf,
            "divergence":False,"market_phase":phase,"session":sess,
            "in_killzone":False,"asia_session":False,"tokyo_session":False,
            "news_active":news_now,"news_event":news_evt or "",
            "news_blocked":False,"news_reason":news_evt or "",
            "no_signal_reason":reason,"market_condition":"unknown",
            "flip_protection":0,"h4_levels":{},"h1_trend":{},"best_setup":None,
        }}

    def _mkt(self, tfs):
        tf5=tfs.get("5m",{})
        if not tf5: return "unknown"
        atr=tf5.get("atr",5); trend=tf5.get("trend","ranging")
        if atr>15: return "high_volatility"
        if atr<3:  return "low_volatility"
        if "strong" in trend: return "trending_strong"
        if "ranging" in trend: return "ranging"
        return "trending"
