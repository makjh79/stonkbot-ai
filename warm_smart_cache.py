#!/usr/bin/env python3
"""
Pre-warm the smart-money yfinance cache for the watchlist universe.
Run once per day before signal_engine.py so the main pipeline never blocks.
"""

import concurrent.futures
import json
import logging
import sys
from pathlib import Path

from smart_money_factors import _fetch_yf_estimates, _fetch_yf_info, _fetch_yf_insider, _save_cache

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

DEFAULT_UNIVERSE_FILE = Path(__file__).resolve().parent / "universe.json"


def _load_universe() -> list:
    p = Path(__file__).resolve().parent / "signals.json"
    if p.exists():
        try:
            raw = json.load(open(p))
            symbols = [s["symbol"] for s in raw.get("signals", [])]
            if symbols:
                return symbols
        except Exception:
            pass
    if DEFAULT_UNIVERSE_FILE.exists():
        return json.load(open(DEFAULT_UNIVERSE_FILE))
    # Fallback: common large-cap universe used by stonkbot
    return [
        "AAPL","MSFT","GOOGL","AMZN","META","NVDA","NFLX","CRM","ORCL","ADBE","INTU","IBM","INTC","SNOW","MDB",
        "GTLB","CFLT","ESTC","PSTG","DOCN","VEEV","TEAM","NOW","NET","DDOG","OKTA","PATH","PLTR","UBER","ABNB",
        "EXPE","SPOT","ROKU","PINS","SNAP","TTD","SHOP","PYPL","SQ","V","MA","AXP","JPM","BAC","GS","MS","WFC",
        "C","COF","DFS","BLK","BK","STT","SPGI","ICE","CME","NDAQ","CBOE","MCO","FIS","FISV","GPN","IT","CTSH",
        "ACN","IBM","ORCL","SAP","ADP","PAYX","LDOS","SAIC","BAH","KBR","CACI","LMT","RTX","NOC","GD","HII","BA",
        "GE","HWM","TDG","ROK","PH","ITW","EMR","ETN","ABBV","LLY","JNJ","PFE","MRK","UNH","ABT","TMO","DHR","BMY",
        "AMGN","GILD","REGN","VRTX","BIIB","ZTS","ELV","CI","HUM","CVS","ABC","CAH","MCK","JCI","OTIS","CARR","TT",
        "GEV","CSX","UNP","NSC","UPS","FDX","CHRW","JBHT","ODFL","LSTR","MAR","HLT","ABNB","CCL","RCL","NCLH","DRI",
        "MCD","SBUX","CMG","YUM","DPZ","WING","COST","WMT","TGT","HD","LOW","NKE","LULU","TJX","ROST","DG","DLTR",
        "PG","KO","PEP","WMT","CL","CHD","KMB","EL","GIS","CPB","CAG","SJM","HSY","MDLZ","KHC","MNST","STZ","BF.B",
        "MO","PM","CVX","XOM","COP","OXY","EOG","SLB","HAL","BKR","PSX","VLO","MPC","WMB","KMI","OKE","EPD","ET",
        "DUK","SO","D","AEP","EXC","SRE","XEL","ED","PEG","EIX","ES","WEC","AWK","CWT","ECL","SHW","APD","DD","DOW",
        "LYB","PPG","IFF","NUE","STLD","FCX","AA","NEM","GOLD","FMC","CF","MOS","DE","CAT","AGCO","CNHI","PCAR",
        "OSK","TEX","VMI","MMM","HON","GE","RTX","LMT","NOC","GD","TDG","HWM","ROK","PH","ITW","DOV","EMR","ETN",
        "CMI","PCAR","WAB","FTV","IR","CARR","OTIS","TT","GEV","AMCR","BALL","PKG","IP","WRK","AES","NRG","VST",
        "NEE","AEP","DUK","SO","D","SRE","XEL","ED","EIX","PEG","ES","WEC","AWK","ATO","NI","CMS","CNP","LNT",
        "HST","BXP","VTR","WELL","PEAK","O","DLR","PLD","AMT","CCI","SBAC","EQIX","SPG","KIM","REG","FRT","VNO",
        "ARE","BIO","TECH","QGEN","A","WAT","PKI","DHR","TMO","MTD","BR","FDS","MCO","SPGI","ICE","CME","NDAQ",
        "CBOE","MKTX","TW","COIN","HOOD","HOOD","AFRM","SOFI","LC","UPST","RKT","PGR","ALL","TRV","CB","CINF","WRB",
        "HIG","PFG","L","MET","PRU","AFL","UNM","CNO","RGA","RE","AON","AJG","BRO","MMC","WLTW","WTW","ACGL","RNR",
        "AXS","RLI","TRV","AAPL","MSFT","GOOGL","AMZN","META","NVDA","TSLA","AVGO","TXN","AMD","QCOM","INTC","MU",
        "LRCX","KLAC","AMAT","SNPS","CDNS","MRVL","NXPI","ON","MPWR","RMBS","SWKS","QRVO","MCHP","ADSK","ANSS","CDW",
        "EPAM","FIVN","PAYC","DAY","HUBS","S","OKTA","CRWD","ZS","PANW","FTNT","CYBR","RPD","VRNS","TENB","SPLK",
        "NOW","PLTR","AI","BIGC","SQSP","WIX","DUOL","UDMY","ZM","RNG","FSLY","NET","DDOG","MDB","GTLB","CFLT",
        "ESTC","PSTG","SNOW","VEEV","DOCN","TEAM","ASAN","MNDY","SMAR","HCP","AVDX","NCNO","GLBE","DLO","BILL",
        "GPN","FIS","FISV","FI","BR","FDS","MCO","SPGI","V","MA","AXP","COF","DFS","SYF","ALLY","SOFI","AFRM",
        "HOOD","UPST","LC","RKT","PGR","ALL","TRV","CB","CINF","WRB","HIG","PFG","L","MET","PRU","AFL","UNM",
        "CNO","RGA","RE","AON","AJG","BRO","MMC","WTW","ACGL","RNR","AXS","RLI","TRV","KRE","SCHW","IBKR","CME",
        "NDAQ","ICE","SPGI","MCO","FDS","BR","FI","GPN","V","MA","AXP","DFS","COF","JPM","BAC","C","WFC","GS",
        "MS","BX","KKR","CG","APO","TPG","ARES","OAK","PJT","EVR","MC","PJT","APO","BX","KKR","CG","TPG","ARES",
        "OAK","MC","PJT","EVR","HLI","PWP","LAZ","GIB","ACN","CTSH","INFY","WIT","EPAM","LTIM","DOX","CSLT","PSN",
        "SAIC","LDOS","KBR","BAH","CACI","MANT","HII","LMT","NOC","GD","RTX","TDG","HWM","GE","HON","ITW","PH",
        "ROK","EMR","ETN","DOV","CMI","PCAR","WAB","FTV","IR","CARR","OTIS","TT","GEV","AMCR","BALL","PKG","IP",
    ]


def warm_one(symbol: str) -> bool:
    try:
        _fetch_yf_info(symbol)
        _fetch_yf_estimates(symbol)
        _fetch_yf_insider(symbol)
        return True
    except Exception as e:
        logger.warning("Failed to warm %s: %s", symbol, e)
        return False


def main():
    universe = _load_universe()
    logger.info(f"Warming smart-money cache for {len(universe)} symbols...")
    ok = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(warm_one, s): s for s in universe}
        for future in concurrent.futures.as_completed(futures):
            symbol = futures[future]
            try:
                if future.result():
                    ok += 1
            except Exception as e:
                logger.warning("Exception for %s: %s", symbol, e)
    logger.info(f"Smart-money cache warmed: {ok}/{len(universe)} symbols OK")
    # Do not overwrite cache here — each fetch already wrote atomically via smart_money_factors.


if __name__ == "__main__":
    main()
