"""
Signal Learning Engine v2.0
============================
- Records every signal permanently until TP/SL hit
- Tracks outcomes automatically every cycle
- Win rate analysis by session/phase/setup type/TF
- Adaptive weight adjustment based on real performance
- Market pattern memory for XAUUSD
- BD time (UTC+6) on every signal
"""

import os, json, sqlite3, logging, time
from datetime import datetime, timezone, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
DB_PATH  = DATA_DIR / "signals.db"
BD_OFFSET = timedelta(hours=6)  # Bangladesh = UTC+6


def _bd_time(ts=None):
    """Convert UTC timestamp to BD time string."""
    if ts:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc) + BD_OFFSET
    else:
        dt = datetime.now(timezone.utc) + BD_OFFSET
    return dt.strftime("%Y-%m-%d %H:%M:%S BD")


def _bd_time_short(ts=None):
    if ts:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc) + BD_OFFSET
    else:
        dt = datetime.now(timezone.utc) + BD_OFFSET
    return dt.strftime("%d %b %H:%M BD")


def _get_conn():
    DATA_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = _get_conn(); c = conn.cursor()

    c.execute("""CREATE TABLE IF NOT EXISTS signals (
        id               TEXT PRIMARY KEY,
        created_at       REAL NOT NULL,
        created_utc      TEXT,
        created_bd       TEXT,
        direction        TEXT,
        timeframe        TEXT,
        setup_type       TEXT,
        score            REAL,
        confidence       INTEGER,
        entry            REAL,
        sl               REAL,
        tp1              REAL,
        tp2              REAL,
        tp3              REAL,
        sl_pips          REAL,
        rr1              REAL,
        rr2              REAL,
        rr3              REAL,
        session          TEXT,
        market_phase     TEXT,
        htf_bias         TEXT,
        ltf_direction    TEXT,
        htf_aligned      INTEGER,
        divergence       INTEGER,
        confluence_json  TEXT,
        confluence_count INTEGER,
        lot_size         REAL,
        risk_pct         REAL,
        data_source      TEXT,
        sl_explanation   TEXT,
        signal_status    TEXT DEFAULT 'FRESH',
        vwap_position    TEXT,
        -- Outcome
        outcome          TEXT DEFAULT 'open',
        outcome_price    REAL,
        outcome_at       REAL,
        outcome_bd       TEXT,
        outcome_pips     REAL,
        outcome_pnl      REAL,
        tp_level_hit     INTEGER DEFAULT 0,
        bars_to_outcome  INTEGER,
        -- Sentiment at signal time
        sentiment        TEXT,
        sentiment_score  REAL
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS confluence_stats (
        factor          TEXT PRIMARY KEY,
        total_seen      INTEGER DEFAULT 0,
        wins            INTEGER DEFAULT 0,
        losses          INTEGER DEFAULT 0,
        avg_rr_when_win REAL DEFAULT 0,
        last_updated    REAL
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS adaptive_weights (
        factor      TEXT PRIMARY KEY,
        base_weight REAL DEFAULT 1.0,
        adj_weight  REAL DEFAULT 1.0,
        updated_at  REAL,
        sample_size INTEGER DEFAULT 0
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS session_stats (
        session       TEXT PRIMARY KEY,
        total_signals INTEGER DEFAULT 0,
        wins          INTEGER DEFAULT 0,
        losses        INTEGER DEFAULT 0,
        avg_score     REAL DEFAULT 0,
        last_updated  REAL
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS market_patterns (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        pattern_type  TEXT,
        description   TEXT,
        session       TEXT,
        direction     TEXT,
        win_rate      REAL,
        sample_size   INTEGER DEFAULT 1,
        first_seen    REAL,
        last_seen     REAL
    )""")

    c.execute("""CREATE TABLE IF NOT EXISTS market_obs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        observed_at REAL,
        session     TEXT,
        hour_utc    INTEGER,
        price       REAL,
        htf_bias    TEXT,
        ltf_bias    TEXT,
        phase       TEXT,
        atr         REAL,
        rsi_1m      REAL,
        vol_ratio   REAL,
        divergence  INTEGER,
        num_signals INTEGER,
        sentiment   TEXT
    )""")

    # Indexes for fast queries
    c.execute("CREATE INDEX IF NOT EXISTS idx_signals_outcome ON signals(outcome)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_signals_session ON signals(session)")

    # Migration: add columns if they don't exist (handles upgrades from older DB)
    _migrate_db(c)

    conn.commit(); conn.close()
    logger.info(f"Learning DB ready: {DB_PATH}")


def _migrate_db(cursor):
    """Add missing columns to existing database — safe to run multiple times."""
    migrations = [
        ("signals", "created_bd",      "TEXT DEFAULT ''"),
        ("signals", "outcome_bd",       "TEXT DEFAULT ''"),
        ("signals", "sl_explanation",   "TEXT DEFAULT ''"),
        ("signals", "signal_status",    "TEXT DEFAULT 'FRESH'"),
        ("signals", "vwap_position",    "TEXT DEFAULT ''"),
        ("signals", "sentiment",        "TEXT DEFAULT ''"),
        ("signals", "sentiment_score",  "REAL DEFAULT 0"),
        ("signals", "ltf_direction",    "TEXT DEFAULT ''"),
        ("signals", "htf_aligned",      "INTEGER DEFAULT 1"),
        ("signals", "divergence",       "INTEGER DEFAULT 0"),
        ("signals", "rr3",              "REAL DEFAULT 0"),
        ("signals", "tp3",              "REAL DEFAULT 0"),
        ("market_obs", "sentiment",     "TEXT DEFAULT ''"),
    ]
    for table, col, col_type in migrations:
        try:
            cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
            logger.debug(f"DB migration: added {table}.{col}")
        except Exception:
            pass  # column already exists — ignore


def record_signal(signal: dict, analysis: dict, data_source: str = ""):
    """Save signal — never overwrites existing records."""
    try:
        conn = _get_conn(); c = conn.cursor()
        now  = time.time()
        # Check if already exists
        existing = c.execute("SELECT id FROM signals WHERE id=?",
                             (signal.get("id",""),)).fetchone()
        if existing:
            conn.close(); return

        vwap_pos = ""
        try:
            vwap_pos = signal.get("vwap",{}).get("exec_tf",{}).get("position","")
        except: pass

        sentiment     = ""
        sentiment_sc  = 0.0
        try:
            sent_data    = analysis.get("sentiment",{})
            sentiment    = sent_data.get("sentiment","")
            sentiment_sc = sent_data.get("sentiment_score",0.0)
        except: pass

        c.execute("""INSERT OR IGNORE INTO signals
            (id,created_at,created_utc,created_bd,direction,timeframe,setup_type,
             score,confidence,entry,sl,tp1,tp2,tp3,sl_pips,rr1,rr2,rr3,
             session,market_phase,htf_bias,ltf_direction,htf_aligned,divergence,
             confluence_json,confluence_count,lot_size,risk_pct,data_source,
             sl_explanation,signal_status,vwap_position,outcome,sentiment,sentiment_score)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            signal.get("id",""),
            now,
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            _bd_time(now),
            signal.get("direction",""),
            signal.get("timeframe",""),
            signal.get("setup_type",""),
            signal.get("score",0),
            signal.get("confidence",0),
            signal.get("entry",0),
            signal.get("sl",0),
            signal.get("tp1",0),
            signal.get("tp2",0),
            signal.get("tp3",0),
            signal.get("sl_pips",0),
            signal.get("rr1",0),
            signal.get("rr2",0),
            signal.get("rr3",0),
            signal.get("session",""),
            signal.get("market_phase",""),
            signal.get("htf_bias",""),
            signal.get("ltf_direction",""),
            1 if signal.get("htf_aligned",True) else 0,
            1 if not signal.get("htf_aligned",True) else 0,
            json.dumps(signal.get("confluence",[])),
            signal.get("confluence_count",0),
            signal.get("lot_size",0.01),
            signal.get("risk_pct",1.0),
            data_source or signal.get("data_source",""),
            signal.get("sl_explanation",""),
            signal.get("signal_status","FRESH"),
            vwap_pos,
            "open",
            sentiment,
            float(sentiment_sc),
        ))
        conn.commit(); conn.close()
        logger.debug(f"Signal recorded: {signal.get('id','')[:8]} {signal.get('direction')} "
                     f"{signal.get('timeframe')} @ {_bd_time_short(now)}")
    except Exception as e:
        logger.error(f"record_signal error: {e}")


def update_outcome(signal_id: str, current_price: float, current_time: float = None):
    """Check if open signal hit TP/SL. Called every refresh cycle."""
    if current_time is None:
        current_time = time.time()
    try:
        conn = _get_conn(); c = conn.cursor()
        row  = c.execute(
            "SELECT * FROM signals WHERE id=? AND outcome='open'", (signal_id,)
        ).fetchone()
        if not row:
            conn.close(); return None

        direction = row["direction"]
        entry     = row["entry"]
        sl        = row["sl"]
        tp1       = row["tp1"]
        tp2       = row["tp2"]
        tp3       = row["tp3"]
        created   = row["created_at"]
        sl_pips   = row["sl_pips"] or 1

        outcome = None; tp_hit = 0; pnl_pips = 0

        if direction == "BUY":
            if current_price <= sl:
                outcome = "sl_hit"; pnl_pips = current_price - entry
            elif tp3 and current_price >= tp3:
                outcome = "tp3_hit"; tp_hit = 3; pnl_pips = current_price - entry
            elif tp2 and current_price >= tp2:
                outcome = "tp2_hit"; tp_hit = 2; pnl_pips = current_price - entry
            elif tp1 and current_price >= tp1:
                outcome = "tp1_hit"; tp_hit = 1; pnl_pips = current_price - entry
        else:
            if current_price >= sl:
                outcome = "sl_hit"; pnl_pips = entry - current_price
            elif tp3 and current_price <= tp3:
                outcome = "tp3_hit"; tp_hit = 3; pnl_pips = entry - current_price
            elif tp2 and current_price <= tp2:
                outcome = "tp2_hit"; tp_hit = 2; pnl_pips = entry - current_price
            elif tp1 and current_price <= tp1:
                outcome = "tp1_hit"; tp_hit = 1; pnl_pips = entry - current_price

        # Auto-expire after 48 hours
        if outcome is None and (current_time - created) > 172800:
            outcome = "expired"

        if outcome:
            bars    = int((current_time - created) / 60)
            pnl_usd = round(pnl_pips * (row["lot_size"] or 0.01) * 100, 2)
            bd_now  = _bd_time(current_time)

            c.execute("""UPDATE signals SET
                outcome=?, outcome_price=?, outcome_at=?, outcome_bd=?,
                outcome_pips=?, outcome_pnl=?, tp_level_hit=?, bars_to_outcome=?
                WHERE id=?
            """, (outcome, current_price, current_time, bd_now,
                  round(pnl_pips,2), pnl_usd, tp_hit, bars, signal_id))
            conn.commit()

            icon = "✅" if "tp" in outcome else ("❌" if outcome=="sl_hit" else "⏰")
            logger.info(f"{icon} Signal {signal_id[:8]} → {outcome} @ ${current_price:.2f} "
                        f"pnl={pnl_usd:+.2f} [{bd_now}]")

            if outcome != "expired":
                _update_confluence_stats(c, row, outcome)
                conn.commit()

        conn.close()
        return outcome
    except Exception as e:
        logger.error(f"update_outcome error: {e}"); return None


def _update_confluence_stats(cursor, row, outcome):
    is_win = "tp" in outcome
    rr     = row["rr1"] or 0
    try:
        factors = json.loads(row["confluence_json"] or "[]")
        for factor in factors:
            key = str(factor)[:50]
            cursor.execute("""
                INSERT INTO confluence_stats
                    (factor,total_seen,wins,losses,avg_rr_when_win,last_updated)
                VALUES (?,1,?,?,?,?)
                ON CONFLICT(factor) DO UPDATE SET
                    total_seen=total_seen+1,
                    wins=wins+?,
                    losses=losses+?,
                    avg_rr_when_win=CASE WHEN ? THEN
                        (avg_rr_when_win*(wins)+?)/(wins+1)
                    ELSE avg_rr_when_win END,
                    last_updated=?
            """, (key, 1 if is_win else 0, 0 if is_win else 1, rr, time.time(),
                  1 if is_win else 0, 0 if is_win else 1, is_win, rr, time.time()))
    except Exception as e:
        logger.debug(f"confluence_stats error: {e}")


def record_market_obs(analysis: dict, signals: dict):
    try:
        conn = _get_conn(); c = conn.cursor()
        tfs  = analysis.get("timeframes",{})
        summ = signals.get("summary",{})
        tf1m = tfs.get("1m",{})
        ind  = tf1m.get("indicators",{})
        sent = analysis.get("sentiment",{}).get("sentiment","")
        c.execute("""INSERT INTO market_obs
            (observed_at,session,hour_utc,price,htf_bias,ltf_bias,phase,
             atr,rsi_1m,vol_ratio,divergence,num_signals,sentiment)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (time.time(), summ.get("session",""),
              datetime.now(timezone.utc).hour,
              analysis.get("current_price",0),
              summ.get("htf_bias",""), summ.get("ltf_consensus",""),
              summ.get("market_phase",""),
              tf1m.get("atr",0), ind.get("rsi",0),
              ind.get("volume_ratio",1),
              1 if summ.get("divergence") else 0,
              len(signals.get("signals",[])), sent))
        conn.commit(); conn.close()
    except Exception as e:
        logger.debug(f"record_market_obs error: {e}")


def get_open_signals() -> list:
    """Get all currently open signals (not yet hit TP or SL)."""
    try:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT id,created_bd,direction,timeframe,setup_type,score,confidence,
                   entry,sl,tp1,tp2,tp3,rr1,rr2,sl_pips,lot_size,risk_pct,
                   session,market_phase,htf_bias,sl_explanation,signal_status,
                   vwap_position,sentiment
            FROM signals WHERE outcome='open'
            ORDER BY created_at DESC
        """).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"get_open_signals: {e}"); return []


def get_closed_signals(limit=100) -> list:
    """Get closed signals (TP/SL hit or expired)."""
    try:
        conn = _get_conn()
        rows = conn.execute("""
            SELECT id,created_bd,outcome_bd,direction,timeframe,setup_type,
                   score,confidence,entry,sl,tp1,tp2,tp3,rr1,rr2,sl_pips,
                   lot_size,outcome,outcome_price,outcome_pips,outcome_pnl,
                   tp_level_hit,bars_to_outcome,session,market_phase,htf_bias,
                   signal_status,sentiment,sl_explanation
            FROM signals
            WHERE outcome != 'open'
            ORDER BY outcome_at DESC LIMIT ?
        """, (limit,)).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"get_closed_signals: {e}"); return []


def get_performance_stats(days=30) -> dict:
    """Comprehensive performance statistics."""
    try:
        conn  = _get_conn(); c = conn.cursor()
        since = time.time() - days * 86400

        total = c.execute(
            "SELECT COUNT(*) FROM signals WHERE created_at>? AND outcome!='open'",
            (since,)).fetchone()[0]

        if total == 0:
            conn.close()
            return {"total_closed":0, "total_open": _count_open(c),
                    "message":f"No closed signals in last {days} days yet"}

        wins   = c.execute("SELECT COUNT(*) FROM signals WHERE created_at>? AND outcome LIKE 'tp%'",
                           (since,)).fetchone()[0]
        losses = c.execute("SELECT COUNT(*) FROM signals WHERE created_at>? AND outcome='sl_hit'",
                           (since,)).fetchone()[0]
        open_n = _count_open(c)
        wr     = round(wins/total*100,1) if total>0 else 0

        avg_rr = c.execute(
            "SELECT AVG(outcome_pips/sl_pips) FROM signals "
            "WHERE created_at>? AND outcome LIKE 'tp%' AND sl_pips>0",
            (since,)).fetchone()[0] or 0

        total_pnl = c.execute(
            "SELECT SUM(outcome_pnl) FROM signals "
            "WHERE created_at>? AND outcome NOT IN ('open','expired')",
            (since,)).fetchone()[0] or 0

        # By setup type
        by_type = {}
        for r in c.execute("""SELECT setup_type, COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY setup_type ORDER BY t DESC""", (since,)):
            wr2 = round(r["w"]/r["t"]*100,1) if r["t"]>0 else 0
            by_type[r["setup_type"]] = {"total":r["t"],"wins":r["w"],"win_rate":wr2}

        # By session
        by_session = {}
        for r in c.execute("""SELECT session, COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY session ORDER BY t DESC""", (since,)):
            wr2 = round(r["w"]/r["t"]*100,1) if r["t"]>0 else 0
            by_session[r["session"]] = {"total":r["t"],"wins":r["w"],"win_rate":wr2}

        # By timeframe
        by_tf = {}
        for r in c.execute("""SELECT timeframe, COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY timeframe""", (since,)):
            wr2 = round(r["w"]/r["t"]*100,1) if r["t"]>0 else 0
            by_tf[r["timeframe"]] = {"total":r["t"],"wins":r["w"],"win_rate":wr2}

        # By phase
        by_phase = {}
        for r in c.execute("""SELECT market_phase, COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY market_phase ORDER BY t DESC""", (since,)):
            wr2 = round(r["w"]/r["t"]*100,1) if r["t"]>0 else 0
            by_phase[r["market_phase"]] = {"total":r["t"],"wins":r["w"],"win_rate":wr2}

        # HTF aligned vs counter
        htf_stats = {}
        for aligned, label in [(1,"htf_aligned"),(0,"counter_htf")]:
            r = c.execute("""SELECT COUNT(*) t,
                SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
                FROM signals WHERE created_at>? AND htf_aligned=?
                AND outcome NOT IN ('open','expired')""", (since,aligned)).fetchone()
            if r["t"]>0:
                htf_stats[label] = {"total":r["t"],"wins":r["w"],
                                    "win_rate":round(r["w"]/r["t"]*100,1)}

        # Best confluence factors (min 5 samples)
        best = []
        for r in c.execute("""SELECT factor,total_seen,wins,
            ROUND(wins*100.0/total_seen,1) wr, avg_rr_when_win
            FROM confluence_stats WHERE total_seen>=5
            ORDER BY wr DESC LIMIT 10"""):
            best.append({"factor":r["factor"],"seen":r["total_seen"],
                         "wins":r["wins"],"win_rate":r["wr"],
                         "avg_rr":round(r["avg_rr_when_win"] or 0,2)})

        # Sentiment performance
        by_sentiment = {}
        for r in c.execute("""SELECT sentiment, COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND sentiment!=''
            AND outcome NOT IN ('open','expired')
            GROUP BY sentiment""", (since,)):
            if r["t"]>0:
                by_sentiment[r["sentiment"]] = {
                    "total":r["t"],"wins":r["w"],
                    "win_rate":round(r["w"]/r["t"]*100,1)}

        conn.close()
        return {
            "period_days":    days,
            "total_closed":   total,
            "total_open":     open_n,
            "wins":           wins,
            "losses":         losses,
            "win_rate":       wr,
            "avg_rr_on_win":  round(avg_rr,2),
            "total_pnl_usd":  round(total_pnl,2),
            "by_setup_type":  by_type,
            "by_session":     by_session,
            "by_timeframe":   by_tf,
            "by_phase":       by_phase,
            "htf_vs_counter": htf_stats,
            "by_sentiment":   by_sentiment,
            "best_factors":   best,
        }
    except Exception as e:
        logger.error(f"get_performance_stats error: {e}")
        return {"error":str(e)}


def _count_open(cursor):
    try:
        return cursor.execute("SELECT COUNT(*) FROM signals WHERE outcome='open'").fetchone()[0]
    except: return 0


def get_adaptive_weights() -> dict:
    """Return score weight adjustments based on real win rates (min 10 samples)."""
    try:
        conn = _get_conn(); c = conn.cursor()
        weights = {}
        for r in c.execute("SELECT factor,total_seen, ROUND(wins*100.0/total_seen,1) wr "
                           "FROM confluence_stats WHERE total_seen>=10"):
            wr = r["wr"] or 50
            if   wr>=70: adj=1.40
            elif wr>=60: adj=1.20
            elif wr>=50: adj=1.05
            elif wr>=40: adj=0.90
            else:        adj=0.70
            weights[r["factor"]] = round(adj,2)
        conn.close()
        return weights
    except Exception as e:
        return {}


def analyze_market_patterns() -> list:
    """Identify recurring winning patterns from history."""
    patterns = []
    try:
        conn  = _get_conn(); c = conn.cursor()
        since = time.time() - 30*86400

        # Best time+session combos
        for r in c.execute("""SELECT session,
            CAST(strftime('%H',datetime(created_at,'unixepoch')) AS INTEGER) h,
            COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY session,h HAVING t>=3 ORDER BY w*1.0/t DESC LIMIT 5""", (since,)):
            wr = round(r["w"]/r["t"]*100,1)
            if wr>=60:
                patterns.append({"type":"best_time","win_rate":wr,"sample":r["t"],
                    "description":f"{r['session']} at {r['h']:02d}:00 UTC — {wr}% win rate"})

        # Best phase+session
        for r in c.execute("""SELECT market_phase,session,COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND outcome NOT IN ('open','expired')
            GROUP BY market_phase,session HAVING t>=3
            ORDER BY w*1.0/t DESC LIMIT 5""", (since,)):
            wr = round(r["w"]/r["t"]*100,1)
            if wr>=60:
                patterns.append({"type":"phase_session","win_rate":wr,"sample":r["t"],
                    "description":f"Phase={r['market_phase']} during {r['session']} — {wr}%"})

        # Sentiment vs outcome
        for r in c.execute("""SELECT sentiment,COUNT(*) t,
            SUM(CASE WHEN outcome LIKE 'tp%' THEN 1 ELSE 0 END) w
            FROM signals WHERE created_at>? AND sentiment!=''
            AND outcome NOT IN ('open','expired')
            GROUP BY sentiment HAVING t>=3""", (since,)):
            wr = round(r["w"]/r["t"]*100,1)
            patterns.append({"type":"sentiment","win_rate":wr,"sample":r["t"],
                "description":f"Sentiment={r['sentiment']} → {wr}% win rate ({r['t']} signals)"})

        conn.close()
    except Exception as e:
        logger.error(f"analyze_market_patterns: {e}")
    return sorted(patterns, key=lambda x: -x.get("win_rate",0))


def format_performance_telegram(stats: dict) -> str:
    if "error" in stats:
        return f"Performance error: {stats['error']}"
    if stats.get("total_closed",0) == 0:
        return (f"📊 <b>Performance Report</b>\n\n"
                f"Open signals: {stats.get('total_open',0)}\n"
                f"No closed signals yet — signals persist until TP/SL hit.")

    s = stats
    lines = [
        f"📊 <b>XAUUSD Performance — {s['period_days']} Days</b>\n",
        f"Closed: {s['total_closed']}  |  Open: {s['total_open']}",
        f"Win rate: <b>{s['win_rate']}%</b>  ({s['wins']}W / {s['losses']}L)",
        f"Avg RR on wins: 1:{s['avg_rr_on_win']}",
        f"Total P&L: ${s['total_pnl_usd']:+.2f}\n",
    ]
    if s.get("by_setup_type"):
        lines.append("<b>By Setup:</b>")
        for st, d in sorted(s["by_setup_type"].items(), key=lambda x:-x[1]["win_rate"]):
            lines.append(f"  {st.upper():11s} {d['win_rate']:5.1f}%  ({d['total']})")
    if s.get("by_session"):
        lines.append("\n<b>By Session:</b>")
        for se, d in sorted(s["by_session"].items(), key=lambda x:-x[1]["win_rate"]):
            lines.append(f"  {se:20s} {d['win_rate']:5.1f}%  ({d['total']})")
    if s.get("by_sentiment"):
        lines.append("\n<b>By Sentiment:</b>")
        for se, d in sorted(s["by_sentiment"].items(), key=lambda x:-x[1]["win_rate"]):
            lines.append(f"  {se:18s} {d['win_rate']:5.1f}%  ({d['total']})")
    pats = analyze_market_patterns()
    if pats:
        lines.append("\n<b>Patterns Discovered:</b>")
        for p in pats[:3]:
            lines.append(f"  {p['description']}")
    return "\n".join(lines)


init_db()
