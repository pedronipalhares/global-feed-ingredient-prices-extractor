"""
Extractor for monthly fish-feed ingredient prices (salmon feed cost inputs).

GLOBAL_FEED_INGREDIENT_PRICES_MONTHLY -- long format, one row per
(date, Commodity, Source), columns:
    date, Commodity, Spec, Source, Source_Code, Unit, Value

Sources (all public, no key):

1. World Bank Commodity Price Data ("Pink Sheet"), CMO-Historical-Data-Monthly.xlsx,
   sheet "Monthly Prices", nominal USD. Link is scraped from
   https://www.worldbank.org/en/research/commodity-markets (the file path carries a
   release hash that changes each month). Published ~2nd business day of the month
   with the previous month's average (lag ~1 month).
     Fish meal      German/Danish 64% FOB Bremen (2021-06/2026), herring meal 64%
                    FOB North Germany from Jul-2026 -- NOT Peru (WB switched in 1999)
     Rapeseed oil   Dutch, FOB Rotterdam (from 2002)
     Soybean meal, Soybeans, Soybean oil, Palm oil, Sunflower oil, Maize, Wheat (US HRW)
2. IMF Primary Commodity Price System (PCPS), SDMX 3.0 API at api.imf.org, only
   where it adds something the Pink Sheet lacks:
     PFSHMEAL  Fishmeal, Peru 65% protein, CIF (the Peru benchmark), from 1992
     PROIL     Rapeseed oil, crude, FOB Rotterdam, from 1992 (Pink Sheet starts 2002;
               the two track closely, median gap ~USD 14/t)
   The IMF PCPS has no fish oil series. Other IMF feed series (PSMEA, PSOIL, PSOYB,
   PMAIZMT, PWHEAMT, PPOIL) are shorter than the Pink Sheet equivalents and are skipped.
3. Banco Central de Reserva del Peru (BCRPData API), traditional exports, Peru:
     PN38766BM  Fishmeal export price (FOB unit value, US$/t), from 2012
     PN38769BM  Fish oil export price (FOB unit value, US$/t), from 2012
   These are customs unit values (value / volume), so months with very small
   shipments (closed season) are noisy. Lag ~1.5 months.
   This is the only official machine-readable fish oil price found; IFFO, Oil World
   and FAO GLOBEFISH fish oil quotes are subscription or PDF only.

Usage:
    python extractors/global_feed_ingredient_prices.py --csv-only   # fetch + save CSV only
    python extractors/global_feed_ingredient_prices.py              # pipeline entry (CSV + offline_io hook)
"""
import io
import logging
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests as rq

from import_utils import save_dataset

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

WB_PAGE = "https://www.worldbank.org/en/research/commodity-markets"
# Fallback if the page cannot be scraped (Oct-2026 release).
WB_FALLBACK = ("https://thedocs.worldbank.org/en/doc/74e8be41ceb20fa0da750cda2f6b9e4e-0050012026/"
               "related/CMO-Historical-Data-Monthly.xlsx")

# Pink Sheet column header -> (Commodity, Spec)
WB_SERIES = {
    "Fish meal": ("Fishmeal", "Germany/Denmark 64% protein FOB Bremen; herring meal 64% FOB North Germany from Jul-2026"),
    "Rapeseed oil": ("Rapeseed oil", "Dutch, FOB Rotterdam"),
    "Soybean meal": ("Soybean meal", "48% protein; US FOB Rotterdam from 2025, Brazil CIF Rotterdam before"),
    "Soybeans": ("Soybeans", "US FOB Gulf from 2025, CIF Rotterdam before"),
    "Soybean oil": ("Soybean oil", "Crude degummed; US FOB Gulf from 2025, Dutch FOB/EXW before"),
    "Palm oil": ("Palm oil", "Malaysia; spec changes over time (RBD FOB from 2026)"),
    "Sunflower oil": ("Sunflower oil", "EU, FOB Rotterdam"),
    "Maize": ("Maize", "US No.2 yellow, FOB Gulf"),
    "Wheat, US HRW": ("Wheat", "US No.2 hard red winter, FOB Gulf"),
}

IMF_URL = ("https://api.imf.org/external/sdmx/3.0/data/dataflow/IMF.RES/PCPS/+/"
           "G001.{codes}.USD.M")
IMF_SERIES = {
    "PFSHMEAL": ("Fishmeal", "Peru 65% protein, CIF"),
    "PROIL": ("Rapeseed oil", "Crude, FOB Rotterdam"),
}

BCRP_URL = "https://estadisticas.bcrp.gob.pe/estadisticas/series/api/{codes}/json/{start}/{end}"
BCRP_SERIES = {
    "PN38766BM": ("Fishmeal", "Peru export FOB unit value (BCRP, customs)"),
    "PN38769BM": ("Fish oil", "Peru export FOB unit value (BCRP, customs)"),
}
BCRP_MONTHS = {"Ene": 1, "Feb": 2, "Mar": 3, "Abr": 4, "May": 5, "Jun": 6, "Jul": 7,
               "Ago": 8, "Set": 9, "Sep": 9, "Oct": 10, "Nov": 11, "Dic": 12}

COLUMNS = ["date", "Commodity", "Spec", "Source", "Source_Code", "Unit", "Value"]


def _get(url, headers=None, timeout=(30, 180), tries=3):
    last = None
    for i in range(tries):
        try:
            r = rq.get(url, headers={**UA, **(headers or {})}, timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            logger.warning(f"GET failed ({i + 1}/{tries}) {url[:120]}: {e}")
            time.sleep(3 * (i + 1))
    raise last


def bcrp_period(name: str) -> pd.Timestamp:
    """'Ago.2026' -> 2026-08-01."""
    mon, year = name.split(".")
    return pd.Timestamp(int(year), BCRP_MONTHS[mon[:3]], 1)


class GlobalFeedIngredientPricesExtractor:
    """World Bank Pink Sheet + IMF PCPS + BCRP Peru fishmeal / fish oil prices."""

    def __init__(self):
        self.filename = "GLOBAL_FEED_INGREDIENT_PRICES_MONTHLY.csv"

    # -- World Bank ---------------------------------------------------------
    def _wb_url(self) -> str:
        try:
            html = _get(WB_PAGE).text
            links = re.findall(r'https?://[^"\']*CMO-Historical-Data-Monthly\.xlsx', html)
            if links:
                return links[0]
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not scrape Pink Sheet link: {e}")
        logger.warning("Using fallback Pink Sheet URL")
        return WB_FALLBACK

    def fetch_world_bank(self) -> pd.DataFrame:
        url = self._wb_url()
        logger.info(f"Fetching World Bank Pink Sheet: {url}")
        raw = pd.read_excel(io.BytesIO(_get(url).content), sheet_name="Monthly Prices", header=None)
        # Row with "Crude oil, average" holds the names; the next row the units.
        hdr = raw.index[raw.iloc[:, 1].astype(str).str.strip() == "Crude oil, average"][0]
        names = [str(x).strip() for x in raw.iloc[hdr]]
        units = [str(x).strip() for x in raw.iloc[hdr + 1]]
        body = raw.iloc[hdr + 2:].copy()
        body = body[body.iloc[:, 0].astype(str).str.match(r"^\d{4}M\d{2}$")]
        dates = pd.to_datetime(body.iloc[:, 0].str.replace("M", "-"), format="%Y-%m")
        out = []
        for col, (commodity, spec) in WB_SERIES.items():
            if col not in names:
                raise KeyError(f"Pink Sheet column '{col}' not found")
            j = names.index(col)
            unit = units[j].strip("()").replace("$/mt", "USD/t")
            vals = pd.to_numeric(body.iloc[:, j], errors="coerce")
            out.append(pd.DataFrame({"date": dates.values, "Commodity": commodity, "Spec": spec,
                                     "Source": "World Bank Pink Sheet", "Source_Code": col,
                                     "Unit": unit, "Value": vals.values}))
        df = pd.concat(out).dropna(subset=["Value"])
        logger.info(f"World Bank: {len(df)} rows")
        return df

    # -- IMF ----------------------------------------------------------------
    def fetch_imf(self) -> pd.DataFrame:
        url = IMF_URL.format(codes="+".join(IMF_SERIES))
        logger.info(f"Fetching IMF PCPS: {url}")
        r = _get(url, headers={"Accept": "application/vnd.sdmx.data+csv;version=2.0.0"})
        raw = pd.read_csv(io.StringIO(r.text))
        df = pd.DataFrame({
            "date": pd.to_datetime(raw["TIME_PERIOD"].str.replace("-M", "-"), format="%Y-%m"),
            "Commodity": raw["INDICATOR"].map(lambda c: IMF_SERIES[c][0]),
            "Spec": raw["INDICATOR"].map(lambda c: IMF_SERIES[c][1]),
            "Source": "IMF PCPS",
            "Source_Code": raw["INDICATOR"],
            "Unit": "USD/t",
            "Value": pd.to_numeric(raw["OBS_VALUE"], errors="coerce"),
        }).dropna(subset=["Value"])
        missing = set(IMF_SERIES) - set(df["Source_Code"])
        if missing:
            raise ValueError(f"IMF series missing from response: {missing}")
        logger.info(f"IMF: {len(df)} rows")
        return df

    # -- BCRP ---------------------------------------------------------------
    def fetch_bcrp(self) -> pd.DataFrame:
        end = f"{pd.Timestamp.today().year}-12"
        url = BCRP_URL.format(codes="-".join(BCRP_SERIES), start="2000-1", end=end)
        logger.info(f"Fetching BCRP: {url}")
        j = _get(url).json()
        rows = []
        for p in j["periods"]:
            d = bcrp_period(p["name"])
            for code, v in zip(BCRP_SERIES, p["values"]):
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    continue  # 'n.d.'
                commodity, spec = BCRP_SERIES[code]
                rows.append((d, commodity, spec, "BCRP (Peru customs)", code, "USD/t", val))
        df = pd.DataFrame(rows, columns=COLUMNS)
        logger.info(f"BCRP: {len(df)} rows")
        return df

    def fetch_data(self) -> pd.DataFrame:
        df = pd.concat([self.fetch_world_bank(), self.fetch_imf(), self.fetch_bcrp()], ignore_index=True)
        df = df[COLUMNS].sort_values(["Commodity", "Source", "date"]).reset_index(drop=True)
        dup = df.duplicated(["date", "Commodity", "Source", "Source_Code"])
        if dup.any():
            raise ValueError(f"{dup.sum()} duplicate rows")
        return df

    def save_to_csv(self, df: pd.DataFrame):
        out = df.copy()
        out["date"] = out["date"].dt.strftime("%Y-%m-%d")
        path = save_dataset(out, self.filename, index=False)
        logger.info(f"Saved {len(out)} rows to {path}")

    def extract(self) -> pd.DataFrame:
        df = self.fetch_data()
        self.save_to_csv(df)
        return df


def run():
    """Fetch, save CSV and pass the series to the offline_io hook (pipeline entry point)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from offline_io import track_run, record_series  # noqa: E402

    with track_run("global_feed_ingredient_prices") as stats:
        df = GlobalFeedIngredientPricesExtractor().extract()
        db = df.assign(date=df["date"].dt.date, value=pd.to_numeric(df["Value"], errors="coerce"))
        db = db.dropna(subset=["value"])
        db["dims"] = db.apply(lambda r: {"commodity": r["Commodity"], "source": r["Source"],
                                         "source_code": r["Source_Code"], "unit": r["Unit"]}, axis=1)
        res = record_series(db[["date", "value", "dims"]], series_id="GLOBAL_FEED_INGREDIENT_PRICES_MONTHLY",
                            run_id=stats["run_id"])
        stats["rows_written"] += res.rows_written
        stats["rows_added"] += res.rows_added
        stats["rows_revised"] += res.rows_revised
        return df


if __name__ == "__main__":
    if "--csv-only" in sys.argv:
        GlobalFeedIngredientPricesExtractor().extract()
    else:
        run()
