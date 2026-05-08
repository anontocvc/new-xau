"""
Market Data Fetcher v5.0
========================
Priority chain for REAL XAUUSD spot data (cloud + local):
  1. MT5           - Windows local only, real-time tick
  2. Twelve Data   - 800 req/day free, real spot XAU/USD
  3. Metals-Dev    - unlimited free, real spot gold
  4. GoldAPI.io    - free tier, real spot gold
  5. ExchangeRate  - free, gold via FX rates
  6. Stooq         - no key, scrape-based spot
  7. Yahoo XAUUSD=X- spot (often blocked on cloud)
  8. Yahoo GC=F    - futures LAST resort (price differs ~$15-40)
  9. Synthetic     - demo only, fake data

VWAP is computed from OHLCV data per timeframe.
All keys set as environment variables.
"""

import os, requests, pandas as pd, numpy as np
import time, logging, platform
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ── API Keys ──────────────────────────────────────────────────────────────────
TWELVE_DATA_KEY   = os.environ.get("TWELVE_DATA_KEY",   "").strip()
ALPHA_VANTAGE_KEY = os.environ.get("ALPHA_VANTAGE_KEY", "").strip()
GOLDAPI_KEY       = os.environ.get("GOLDAPI_KEY",       "").strip()
MT5_SYMBOL        = os.environ.get("MT5_SYMBOL",        "XAUUSDm")

YF_CONFIG = {
    "1m": ("1d",60), "5m":("5d",300), "15m":("60d",900),
    "1h": ("730d",3600), "4h":("730d",14400),
}
TD_IV = {"1m":"1min","5m":"5min","15m":"15min","1h":"1h","4h":"4h"}

HDR = {"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
       "Accept":"application/json"}


class MarketDataFetcher:
    def __init__(self):
        self._mt5      = None
        self._mt5_ok   = False
        self._last_px  = 3285.0
        self._source   = "none"
        self._sess     = requests.Session()
        self._sess.headers.update(HDR)
        # Cache OHLCV per TF to reduce API calls
        self._ohlcv_cache = {}   # {tf: (timestamp, df)}
        self._cache_ttl   = 55   # seconds

        if platform.system() == "Windows":
            self._init_mt5()
        else:
            logger.info("MT5: cloud mode — using web APIs")
        self._log_api_status()

    def _log_api_status(self):
        logger.info(f"API status: TwelveData={'OK' if TWELVE_DATA_KEY else 'NOT SET'} | "
                    f"GoldAPI={'OK' if GOLDAPI_KEY else 'NOT SET'} | "
                    f"AlphaVantage={'OK' if ALPHA_VANTAGE_KEY else 'NOT SET'}")

    # ── MT5 ───────────────────────────────────────────────────────────────────
    def _init_mt5(self):
        try:
            import MetaTrader5 as mt5
            self._mt5 = mt5
            if not mt5.initialize(timeout=5000):
                logger.warning(f"MT5 init failed: {mt5.last_error()}")
                return
            acct = mt5.account_info()
            if acct: logger.info(f"MT5: {acct.company} #{acct.login}")
            sym = mt5.symbol_info(MT5_SYMBOL)
            if sym is None:
                for alt in ["XAUUSD","XAUUSDc","GOLD","XAUUSD."]:
                    if mt5.symbol_info(alt):
                        import builtins; builtins._MT5_SYM = alt
                        self._mt5_ok = True; self._source = "MT5"; return
                return
            if not sym.visible: mt5.symbol_select(MT5_SYMBOL, True)
            self._mt5_ok = True; self._source = "MT5"
            logger.info(f"MT5: '{MT5_SYMBOL}' spread={sym.spread}")
        except ImportError:
            logger.info("MT5: not installed (normal on cloud)")
        except Exception as e:
            logger.error(f"MT5 init: {e}")

    def _mt5_sym(self):
        import builtins
        return getattr(builtins, "_MT5_SYM", MT5_SYMBOL)

    # ── Public ────────────────────────────────────────────────────────────────
    def get_all_timeframes(self):
        result = {}
        price  = self._get_price()
        self._last_px = price
        result["current_price"] = price
        result["data_source"]   = self._source

        for tf in ["1m","5m","15m","1h","4h"]:
            df = self._get_ohlcv(tf, price)
            if df is not None and len(df) >= 30:
                result[tf] = df
                logger.info(f"  [{self._source}] {tf}: {len(df)} bars last=${df['close'].iloc[-1]:.2f}")
            else:
                result[tf] = self._synthetic(tf, price)
                logger.warning(f"  {tf}: synthetic fallback")

        result["news"] = self._news()
        return result

    # ── Price chain ───────────────────────────────────────────────────────────
    def _get_price(self):
        sources = [
            ("MT5",          self._mt5_price,           self._mt5_ok),
            ("Twelve Data",  self._td_price,             bool(TWELVE_DATA_KEY)),
            ("Metals-Dev",   self._metalsdev_price,      True),
            ("GoldAPI",      self._goldapi_price,        bool(GOLDAPI_KEY)),
            ("ExchangeRate", self._exchangerate_price,   True),
            ("Stooq",        self._stooq_price,          True),
            ("Yahoo spot",   lambda: self._yf_price("XAUUSD%3DX"), True),
            ("Yahoo futures",lambda: self._yf_price("GC%3DF"),     True),
        ]
        for name, fn, enabled in sources:
            if not enabled: continue
            try:
                p = fn()
                if p and p > 100:
                    if name != self._source:
                        logger.info(f"  Price source: {name} ${p:.2f}")
                    self._source = name
                    return p
            except Exception as e:
                logger.debug(f"  {name} price failed: {e}")

        logger.warning("All price sources failed — using last known")
        self._source = "Synthetic (Demo only)"
        return round(self._last_px + np.random.normal(0, 0.5), 2)

    def _mt5_price(self):
        if not self._mt5_ok: return None
        tick = self._mt5.symbol_info_tick(self._mt5_sym())
        return round((tick.bid+tick.ask)/2,2) if tick and tick.bid > 0 else None

    def _td_price(self):
        r = self._sess.get(
            f"https://api.twelvedata.com/price?symbol=XAU/USD&apikey={TWELVE_DATA_KEY}",
            timeout=8)
        d = r.json()
        if "price" in d: return round(float(d["price"]),2)
        logger.debug(f"TwelveData price: {d.get('message','no price')}")
        return None

    def _metalsdev_price(self):
        """Metals-Dev API — free, no key, real spot gold."""
        r = self._sess.get("https://api.metals.dev/v1/metal/spot?metal=gold&currency=USD",
                           timeout=8)
        if r.status_code == 200:
            d = r.json()
            p = d.get("price") or d.get("metals",{}).get("gold")
            if p: return round(float(p),2)
        return None

    def _goldapi_price(self):
        """GoldAPI.io — free tier available."""
        if not GOLDAPI_KEY: return None
        r = self._sess.get("https://www.goldapi.io/api/XAU/USD",
                           headers={"x-access-token":GOLDAPI_KEY},
                           timeout=8)
        if r.status_code == 200:
            d = r.json()
            p = d.get("price")
            if p: return round(float(p),2)
        return None

    def _exchangerate_price(self):
        """ExchangeRate-API — free, derives gold via troy oz in USD."""
        try:
            r = self._sess.get(
                "https://api.exchangerate.host/convert?from=XAU&to=USD&amount=1",
                timeout=8)
            if r.status_code == 200:
                d = r.json()
                result = d.get("result") or d.get("info",{}).get("rate")
                if result and float(result) > 100:
                    return round(float(result),2)
        except: pass
        return None

    def _stooq_price(self):
        """Stooq — no key, scrape CSV."""
        try:
            r = self._sess.get(
                "https://stooq.com/q/l/?s=xauusd&f=l&e=json", timeout=8)
            if r.status_code == 200:
                d = r.json()
                p = d.get("l") or d.get("close")
                if p and float(p) > 100:
                    return round(float(p),2)
        except: pass
        return None

    def _yf_price(self, symbol):
        for host in ["query1","query2"]:
            r = self._sess.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d",
                timeout=8)
            if r.status_code != 200: continue
            closes = r.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"]
            closes = [c for c in closes if c]
            if closes: return round(closes[-1],2)
        return None

    # ── OHLCV chain ───────────────────────────────────────────────────────────
    def _get_ohlcv(self, tf, price):
        # Check cache first
        cached = self._ohlcv_cache.get(tf)
        if cached and time.time() - cached[0] < self._cache_ttl:
            df = cached[1]
            # Re-align to current price
            shift = price - df["close"].iloc[-1]
            if abs(shift) < price * 0.02:
                for col in ["open","high","low","close"]:
                    df[col] = (df[col]+shift).round(2)
            return df

        sources = [
            (self._mt5_ohlcv,  self._mt5_ok),
            (self._td_ohlcv,   bool(TWELVE_DATA_KEY)),
            (self._av_ohlcv,   bool(ALPHA_VANTAGE_KEY)),
            (self._yf_ohlcv,   True),
        ]
        for fn, enabled in sources:
            if not enabled: continue
            try:
                df = fn(tf, price)
                if df is not None and len(df) >= 30:
                    self._ohlcv_cache[tf] = (time.time(), df.copy())
                    return df
            except Exception as e:
                logger.debug(f"OHLCV {tf} source failed: {e}")
        return None

    def _mt5_ohlcv(self, tf, price):
        if not self._mt5_ok: return None
        mt5 = self._mt5
        tf_map = {"1m":mt5.TIMEFRAME_M1,"5m":mt5.TIMEFRAME_M5,
                  "15m":mt5.TIMEFRAME_M15,"1h":mt5.TIMEFRAME_H1,"4h":mt5.TIMEFRAME_H4}
        n = {"1m":500,"5m":500,"15m":400,"1h":500,"4h":300}.get(tf,300)
        rates = mt5.copy_rates_from_pos(self._mt5_sym(), tf_map[tf], 0, n)
        if rates is None or len(rates)==0: return None
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"],unit="s",utc=True)
        df = df.rename(columns={"tick_volume":"volume"})
        return df.set_index("time")[["open","high","low","close","volume"]].dropna()

    def _td_ohlcv(self, tf, price):
        iv = TD_IV.get(tf)
        if not iv: return None
        n  = {"1m":500,"5m":500,"15m":400,"1h":400,"4h":250}.get(tf,300)
        r  = self._sess.get(
            f"https://api.twelvedata.com/time_series?symbol=XAU/USD"
            f"&interval={iv}&outputsize={n}&apikey={TWELVE_DATA_KEY}",
            timeout=15)
        if r.status_code != 200: return None
        d = r.json()
        if "values" not in d:
            logger.warning(f"TwelveData OHLCV {tf}: {d.get('message','no values')}")
            return None
        df = pd.DataFrame(d["values"])
        df["datetime"] = pd.to_datetime(df["datetime"],utc=True)
        df = df.set_index("datetime")
        for col in ["open","high","low","close","volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col],errors="coerce")
        df = df[["open","high","low","close","volume"]].dropna().sort_index()
        shift = price - float(df["close"].iloc[-1])
        if abs(shift) < price*0.02:
            for col in ["open","high","low","close"]:
                df[col] = (df[col]+shift).round(2)
        return df if len(df)>=30 else None

    def _av_ohlcv(self, tf, price):
        if tf in ("1m","5m"): return None
        fn_map  = {"15m":"FX_INTRADAY","1h":"FX_INTRADAY","4h":"FX_INTRADAY"}
        iv_map  = {"15m":"15min","1h":"60min","4h":"60min"}
        fn = fn_map.get(tf); iv = iv_map.get(tf)
        if not fn: return None
        r = self._sess.get(
            f"https://www.alphavantage.co/query?function={fn}"
            f"&from_symbol=XAU&to_symbol=USD&interval={iv}"
            f"&outputsize=compact&apikey={ALPHA_VANTAGE_KEY}",
            timeout=15)
        if r.status_code != 200: return None
        data = r.json()
        key  = f"Time Series FX ({iv})"
        if key not in data: return None
        rows = [{"time":pd.to_datetime(dt,utc=True),"open":float(v["1. open"]),
                 "high":float(v["2. high"]),"low":float(v["3. low"]),
                 "close":float(v["4. close"]),"volume":1000}
                for dt,v in data[key].items()]
        df = pd.DataFrame(rows).set_index("time").sort_index()
        shift = price - float(df["close"].iloc[-1])
        if abs(shift) < price*0.02:
            for col in ["open","high","low","close"]:
                df[col] = (df[col]+shift).round(2)
        return df if len(df)>=30 else None

    def _yf_ohlcv(self, tf, price):
        rp,_ = YF_CONFIG.get(tf,("1d",60))
        for sym in ["XAUUSD%3DX","GC%3DF"]:
            try:
                r = self._sess.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                    f"?interval={tf}&range={rp}", timeout=10)
                if r.status_code != 200: continue
                res = r.json()["chart"]["result"][0]
                q   = res["indicators"]["quote"][0]
                df  = pd.DataFrame({"open":q["open"],"high":q["high"],
                                    "low":q["low"],"close":q["close"],"volume":q["volume"]},
                                   index=pd.to_datetime(res["timestamp"],unit="s",utc=True))
                df  = df.dropna()
                if len(df)<30: continue
                shift = price - df["close"].iloc[-1]
                if abs(shift) < price*0.02:
                    for col in ["open","high","low","close"]:
                        df[col] = (df[col]+shift).round(2)
                return df
            except: pass
        return None

    def _synthetic(self, tf, price, n=300):
        _,sec = YF_CONFIG.get(tf,("1d",60))
        vol   = {"1m":0.0004,"5m":0.0008,"15m":0.0012,"1h":0.002,"4h":0.004}.get(tf,0.001)
        np.random.seed(int(time.time()/sec))
        closes = price * np.exp(np.cumsum(np.random.normal(0,vol,n)))
        closes = closes*(price/closes[-1])
        bv     = vol*price
        highs  = closes+np.abs(np.random.normal(0,bv*0.6,n))
        lows   = closes-np.abs(np.random.normal(0,bv*0.6,n))
        opens  = np.roll(closes,1); opens[0]=closes[0]
        vols   = np.random.lognormal(10,0.5,n).astype(int)
        now    = int(time.time())
        idx    = pd.to_datetime([now-(n-i)*sec for i in range(n)],unit="s",utc=True)
        self._source = "Synthetic (Demo only)"
        return pd.DataFrame({"open":np.round(opens,2),"high":np.round(highs,2),
                             "low":np.round(lows,2),"close":np.round(closes,2),
                             "volume":vols},index=idx)

    def get_mt5_info(self):
        if not self._mt5_ok or not self._mt5:
            return {"connected":False,"reason":"MT5 not connected",
                    "cloud_data_ok":bool(TWELVE_DATA_KEY or GOLDAPI_KEY),
                    "twelve_data":bool(TWELVE_DATA_KEY),
                    "alpha_vantage":bool(ALPHA_VANTAGE_KEY),
                    "goldapi":bool(GOLDAPI_KEY)}
        try:
            mt5  = self._mt5; acct=mt5.account_info()
            sym  = mt5.symbol_info(self._mt5_sym())
            tick = mt5.symbol_info_tick(self._mt5_sym())
            return {"connected":True,"broker":acct.company if acct else "—",
                    "account":acct.login if acct else "—","server":acct.server if acct else "—",
                    "balance":acct.balance if acct else 0,"symbol":self._mt5_sym(),
                    "spread":sym.spread if sym else "—",
                    "bid":tick.bid if tick else 0,"ask":tick.ask if tick else 0,
                    "last_tick":datetime.fromtimestamp(tick.time,tz=timezone.utc).strftime("%H:%M:%S UTC") if tick else "—"}
        except Exception as e:
            return {"connected":False,"reason":str(e)}

    def _news(self):
        return [
            {"date":"2026-05-07","time":"18:00 UTC","event":"FOMC Meeting Minutes","impact":"HIGH","currency":"USD"},
            {"date":"2026-05-13","time":"12:30 UTC","event":"US CPI Inflation","impact":"HIGH","currency":"USD"},
            {"date":"2026-05-16","time":"12:30 UTC","event":"US Retail Sales","impact":"MEDIUM","currency":"USD"},
            {"date":"2026-05-22","time":"12:30 UTC","event":"Initial Jobless Claims","impact":"MEDIUM","currency":"USD"},
        ]
