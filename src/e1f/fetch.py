#!/usr/bin/env python
"""e1f data fetcher — populate the SQLite price DB for the ETF universe.

Usage:
    e1f fetch                 # fetch all ETFs in the config
    e1f fetch IE00BM67HK77    # fetch a single ISIN
    e1f fetch --force         # ignore the cache and re-download
    e1f fetch IE00BM67HK77 --replace  # atomically replace one stored series
    e1f fetch --replace               # replace all series in the config
    e1f fetch --replace --portfolio   # replace all series with an open position
    e1f fetch --fallback      # fall back to yfinance when ftgo has no data
    e1f fetch --backfill      # attach daily bars to stored days; nothing else changes

Prices are sourced from ftgo (FT Markets), with an optional yfinance fallback
(enabled via --fallback), and stored in a SQLite DB. ftgo rows also carry the
day's open/high/low/volume bar; yfinance rows carry closes only (ADR-0056).
"""

import argparse
import logging
import sqlite3
import sys
import time
import warnings
from collections.abc import Mapping
from contextlib import closing
from typing import cast

import pandas as pd
import requests
import yfinance as yf
from ftgo import get_historical_prices, get_xid

from e1f.common import (
    BASE_CURRENCY,
    DEFAULT_CONFIG,
    DEFAULT_CURRENCY_META,
    DEFAULT_DB,
    DEFAULT_START_DATE,
    UNSUPPORTED_FX_CURRENCIES,
    ConfigManager,
    CurrencyMetadata,
    ETFDefinition,
    call_with_retry,
    fund_currency_from_name,
    portfolio_isins,
)

logger = logging.getLogger(__name__)

# The daily bar stored next to each close (ADR-0056): `prices` column -> SQLite
# type, and the same fields as `_fetch_ftgo` returns them alongside 'Close'.
_XETRA_VENUE = 'GER'  # preferred among several EUR listings (ADR-0043)
_BAR_COLUMNS = {'open': 'REAL', 'high': 'REAL', 'low': 'REAL', 'volume': 'INTEGER'}
_BAR_SOURCE = tuple(col.capitalize() for col in _BAR_COLUMNS)

PriceRow = tuple[str, str, float, float | None, float | None, float | None, float | None]

_PRICE_UPSERT = (
    "INSERT INTO prices (isin, date, close, open, high, low, volume) "
    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(isin, date) "
)
# --force / --replace: the fetched row wins whole, so a bar never outlives the
# close it was fetched with (a yfinance close clears it).
_OVERWRITE_ROW = (
    "DO UPDATE SET close = excluded.close, open = excluded.open, high = excluded.high, "
    "low = excluded.low, volume = excluded.volume"
)
# Default: the stored close is kept; a fetched bar attaches only to a row with no
# bar whose stored close is the close that bar was fetched with (ADR-0056 §4).
_ATTACH_BAR = (
    "DO UPDATE SET open = excluded.open, high = excluded.high, low = excluded.low, "
    "volume = excluded.volume WHERE prices.low IS NULL AND prices.close = excluded.close"
)
# --backfill: the same attach rule, but an UPDATE, so no day is ever inserted. A
# stored series may come from an earlier pin; inserting days from the current one
# would splice two listings into one series (ADR-0056 §5).
_BACKFILL_BAR = (
    "UPDATE prices SET open = ?, high = ?, low = ?, volume = ? "
    "WHERE isin = ? AND date = ? AND low IS NULL AND close = ?"
)


class DataExtractor:
    """Fetch historical ETF prices and persist them to SQLite."""

    def __init__(
        self,
        config_path: str = DEFAULT_CONFIG,
        db_path: str = DEFAULT_DB,
        start_date: str = DEFAULT_START_DATE,
        end_date: str | None = None,
        force_refresh: bool = False,
        replace: bool = False,
        allow_shrink: bool = False,
        fallback: bool = False,
        currency_meta_path: str = DEFAULT_CURRENCY_META,
        backfill: bool = False,
    ):
        self.config_path = config_path
        self.db_path = db_path
        self.start_date = pd.to_datetime(start_date)
        self.end_date = pd.to_datetime(end_date) if end_date else pd.Timestamp.now()
        self.force_refresh = force_refresh
        self.replace = replace
        self.allow_shrink = allow_shrink
        self.fallback = fallback
        self.backfill = backfill

        # Load config
        self.config_manager = ConfigManager(config_path)
        self.etf_universe = self._load_universe()

        # Pinned ftgo resolution (isin -> {xid, symbol, currency}), so the
        # security we fetch can't drift as FT Markets search ordering changes.
        self.currency_meta_path = currency_meta_path
        self._ftgo_meta = self._load_currency_meta()

        self._init_database()

    @staticmethod
    def _delta(before: pd.DataFrame | None, after: pd.DataFrame,
               col: str) -> tuple[int, int]:
        """(new, replaced) day counts between a pre-save and post-save series.

        `new` are dates in `after` that weren't stored before; `replaced` are
        dates present in both whose value changed (nonzero only for --force /
        --replace, since the default upsert keeps stored values).
        """
        if before is None or before.empty:
            return len(after), 0
        common = after.index.intersection(before.index)
        replaced = int(
            (after[col].loc[common].to_numpy() != before[col].loc[common].to_numpy()).sum()
        )
        return len(after.index.difference(before.index)), replaced

    @staticmethod
    def _changes(new: int | None, replaced: int, total: int) -> str:
        """Human phrase for how a stored series changed: '+N new, M replaced, T total'.

        `new is None` marks an untouched series (cache hit / nothing upstream),
        rendered as a plain total.
        """
        if new is None:
            return f"{total} days"
        parts = [f"+{new} new"]
        if replaced:
            parts.append(f"{replaced} replaced")
        parts.append(f"{total} total")
        return ", ".join(parts)

    @classmethod
    def _summary(cls, isin: str, name: str, source: str, df: pd.DataFrame,
                 ticker: str | None = None, new: int | None = None,
                 replaced: int = 0, bars: int | None = None) -> str:
        """One-line result: ISIN, name, ticker, day changes, source, date range, bars."""
        span = f"{df.index.min():%Y-%m-%d} to {df.index.max():%Y-%m-%d}"
        tag = f" ({ticker})" if ticker else ""
        changes = cls._changes(new, replaced, len(df))
        coverage = "" if bars is None else f" - daily bars {bars}/{len(df)}"
        return f"{isin} {name}{tag} — {source} - {changes} - {span}{coverage}"

    def _load_universe(self) -> dict[str, ETFDefinition]:
        """Load ETF universe from config."""
        config = self.config_manager.config
        universe = {}
        for isin, data in config.get('etfs', {}).items():
            if not data.get('tickers'):
                continue
            universe[isin] = ETFDefinition.from_config(isin, data)
        return universe

    def _load_currency_meta(self) -> CurrencyMetadata:
        return CurrencyMetadata.load(self.currency_meta_path)

    def _save_currency_meta(self) -> None:
        self._ftgo_meta.save(self.currency_meta_path)

    @staticmethod
    def _symbol_currency(symbol: str) -> str:
        """ftgo symbols look like "CSPX:LSE:USD"; currency is the last part."""
        parts = symbol.split(':')
        return parts[-1] if len(parts) >= 3 else ''

    @classmethod
    def _pick_ftgo_listing(cls, resolved: pd.DataFrame, base: str | None) -> pd.Series:
        """Choose one currency-qualified ftgo row (ADR-0002, ADR-0043).

        An EUR listing wins (the valuation currency, no FX), Xetra (``GER``) before
        any other EUR venue. Without one, the share-class currency from the name,
        then USD. Never pin GBX while any ISO listing remains (GBX pence has no
        EUR FX rule, ADR-0010).
        """
        ccy = resolved["symbol"].map(cls._symbol_currency)

        def first_of(wanted: str) -> pd.Series | None:
            hit = resolved[ccy == wanted]
            if wanted == BASE_CURRENCY:
                xetra = hit[hit["symbol"].str.split(":").str[-2] == _XETRA_VENUE]
                hit = xetra if not xetra.empty else hit
            return hit.iloc[0] if not hit.empty else None

        wanted_order = (BASE_CURRENCY, *([base] if base else []), "USD")
        for wanted in wanted_order:
            row = first_of(wanted)
            if row is not None:
                return row
        usable = resolved[~ccy.isin(UNSUPPORTED_FX_CURRENCIES)]
        if not usable.empty:
            return usable.iloc[0]
        return resolved.iloc[0]

    def _resolve_ftgo(self, isin: str) -> dict[str, str]:
        """Resolve an ISIN to a pinned ftgo security {xid, symbol, currency}.

        Searches ftgo by ISIN (precise). Prefers an EUR listing (Xetra first),
        then the share-class currency from the name, then USD (ADR-0043). The result is pinned and
        reused so the security can't drift as FT Markets search ordering
        changes. Raises ValueError if nothing matches.
        """
        if isin in self._ftgo_meta.funds:
            return cast(dict[str, str], self._ftgo_meta.funds[isin])

        matches = get_xid(isin, display_mode="all")  # raises if no matches
        currencies = matches['symbol'].map(self._symbol_currency)
        resolved = matches[currencies != '']
        if resolved.empty:
            raise ValueError(f"No currency-qualified ftgo match for {isin}")
        base = fund_currency_from_name(str(matches.iloc[0].get('name', '')))
        row = self._pick_ftgo_listing(resolved, base)

        symbol = str(row['symbol'])
        resolved = {'xid': str(row['xid']), 'symbol': symbol,
                    'currency': self._symbol_currency(symbol)}
        self._ftgo_meta.funds[isin] = resolved
        self._save_currency_meta()
        logger.info(f"pinned ftgo resolution {isin} -> {symbol} (xid {resolved['xid']})")
        return resolved

    def _init_database(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            # open/high/low/volume are the day's bar, NULL when the source had none
            # (ADR-0056). A pre-bar DB gains them as NULL columns; closes are untouched.
            conn.execute("""
                CREATE TABLE IF NOT EXISTS prices (
                    isin TEXT,
                    date TEXT,
                    close REAL,
                    open REAL,
                    high REAL,
                    low REAL,
                    volume INTEGER,
                    PRIMARY KEY (isin, date)
                )
            """)
            have = {row[1] for row in conn.execute("PRAGMA table_info(prices)")}
            for col, sql_type in _BAR_COLUMNS.items():
                if col not in have:
                    conn.execute(f"ALTER TABLE prices ADD COLUMN {col} {sql_type}")
            # Daily FX series for base-currency normalization (ADR-0010). Rates
            # are ftgo-native: quote units per 1 base (EURUSD ≈ 1.16).
            conn.execute("""
                CREATE TABLE IF NOT EXISTS fx_rates (
                    base TEXT,
                    quote TEXT,
                    date TEXT,
                    rate REAL,
                    PRIMARY KEY (base, quote, date)
                )
            """)
            conn.commit()

    @staticmethod
    def _read_series(conn: sqlite3.Connection, isin: str) -> pd.DataFrame:
        """Date-indexed stored close series for an ISIN.

        Parses dates per-value (format='mixed') so a date-only row next to a
        'YYYY-MM-DD HH:MM:SS' one resolves correctly, and drops rows whose date
        can't be parsed so a corrupt row can't skew cache-freshness math or crash
        strftime downstream. Repairing such rows is what `fetch --replace` is for.
        """
        df = pd.read_sql_query(
            "SELECT date, close FROM prices WHERE isin = ? ORDER BY date",
            conn,
            params=(isin,),
            index_col='date',
        )
        df.index = pd.to_datetime(df.index, format='mixed', errors='coerce')
        return df[df.index.notna()]

    def _is_cached(self, isin: str) -> tuple[bool, pd.DataFrame | None]:
        if self.force_refresh or self.replace:
            return False, None
        if self.backfill:
            # Re-read the full range even when current; `existing` still feeds the
            # new/replaced counts.
            return False, self._stored_series(isin)

        with closing(sqlite3.connect(self.db_path)) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM prices WHERE isin = ?", (isin,))
            count = cursor.fetchone()[0]

            if count == 0:
                return False, None

            df = self._read_series(conn, isin)

            # Refetch up to and including end_date: the last stored day is
            # provisional even when it is today (ADR-0058).
            if not df.empty and not self._past_end(df.index):
                return False, df

            return True, df

    @staticmethod
    def _price_rows(isin: str, df: pd.DataFrame) -> list[PriceRow]:
        """(isin, 'YYYY-MM-DD', close, open, high, low, volume) rows.

        Flattens yfinance's MultiIndex too. A bar is stored whole or not at all:
        a source without bar columns (yfinance) or a day missing any bar field
        stores NULLs (ADR-0056 §3). A Saturday or Sunday row is dropped, since no
        venue trades then (ADR-0059).
        """
        prices = df[['Close']].copy()
        prices.columns = ['close']
        has_bars = all(col in df.columns for col in _BAR_SOURCE)
        for col, source in zip(_BAR_COLUMNS, _BAR_SOURCE, strict=True):
            prices[col] = df[source] if has_bars else float('nan')
        dates = pd.DatetimeIndex(pd.to_datetime(prices.index))
        weekend = dates.weekday >= 5
        if weekend.any():
            logger.warning(f"{isin}: dropped {int(weekend.sum())} weekend row(s) from the "
                           f"source: {', '.join(dates[weekend].strftime('%Y-%m-%d'))}")
        prices = prices[~weekend]
        prices.index = dates[~weekend].strftime('%Y-%m-%d')

        rows: list[PriceRow] = []
        for date, close, open_, high, low, volume in prices.itertuples():
            whole = not any(pd.isna(v) for v in (open_, high, low, volume))
            rows.append((
                isin, str(date), float(close),
                float(open_) if whole else None,
                float(high) if whole else None,
                float(low) if whole else None,
                float(volume) if whole else None,
            ))
        return rows

    def _save_prices(
        self, isin: str, df: pd.DataFrame, provisional: str | None = None
    ) -> None:
        """Persist fetched rows; ``provisional`` is the last stored day ('YYYY-MM-DD').

        A fetch during trading hours stores the day's live price as its close, so
        the last stored day is provisional: it and any later day are written whole
        from the fetch, while earlier days keep their stored close (ADR-0058).
        """
        rows = self._price_rows(isin, df)

        with closing(sqlite3.connect(self.db_path)) as conn:
            if self.backfill:
                conn.executemany(_BACKFILL_BAR, [
                    (open_, high, low, volume, row_isin, date, close)
                    for row_isin, date, close, open_, high, low, volume in rows
                    if low is not None
                ])
            elif self.force_refresh:
                conn.executemany(_PRICE_UPSERT + _OVERWRITE_ROW, rows)
            else:
                # Settled days keep their stored close, only new dates are added,
                # and a bar attaches where one is missing.
                settled = [row for row in rows if provisional is None or row[1] < provisional]
                fresh = [row for row in rows if provisional is not None and row[1] >= provisional]
                conn.executemany(_PRICE_UPSERT + _ATTACH_BAR, settled)
                conn.executemany(_PRICE_UPSERT + _OVERWRITE_ROW, fresh)
            conn.commit()

    @staticmethod
    def _day(since: pd.Timestamp | None) -> str | None:
        """The provisional last stored day as 'YYYY-MM-DD', or None without one."""
        return None if since is None else f"{since:%Y-%m-%d}"

    def _past_end(self, stored: pd.Index) -> bool:
        """Whether the last stored day lies after end_date, the only cache hit."""
        return cast(pd.Timestamp, stored.max()).normalize() > self.end_date.normalize()

    def _request_start(self, stored: pd.Index) -> pd.Timestamp:
        """Start of an incremental request, which re-reads the last stored day.

        ftgo returns nothing when start equals end, so a series already stored up
        to end_date starts at the stored day before it (ADR-0058).
        """
        last = cast(pd.Timestamp, stored.max())
        if last.normalize() < self.end_date.normalize():
            return last
        earlier = stored[stored < last]
        return cast(pd.Timestamp, earlier.max()) if len(earlier) else last - pd.Timedelta(days=1)

    def _bar_count(self, isin: str) -> int:
        """Stored days of an ISIN that carry a daily bar."""
        with closing(sqlite3.connect(self.db_path)) as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM prices WHERE isin = ? AND low IS NOT NULL", (isin,)
            ).fetchone()[0])

    def _replace_prices(self, isin: str, df: pd.DataFrame) -> None:
        """Atomically replace one ISIN's stored series after a successful fetch.

        Refuses to drop any stored date (a hallmark of a truncated upstream
        response) unless --allow-shrink is set, so a partial fetch can't silently
        wipe good history. The fetched series may add or overwrite dates, but by
        default must be a superset of what is stored — which also catches shorter
        ranges, narrower windows, and interior holes.
        """
        rows = self._price_rows(isin, df)

        with closing(sqlite3.connect(self.db_path)) as conn:
            if not self.allow_shrink:
                # Only *parseable* weekday stored dates must be preserved.
                # Unparseable, NULL or weekend rows are corruption that --replace
                # exists to clean out, so they don't count against the fetched
                # series' coverage (and can't leak a literal 'None' into the
                # message). Dates may carry a time component; parse per-value and
                # compare date parts only.
                stored_raw = [
                    row[0] for row in conn.execute(
                        "SELECT date FROM prices WHERE isin = ?", (isin,)
                    )
                ]
                stored_dates = {
                    d.strftime('%Y-%m-%d')
                    for d in pd.to_datetime(stored_raw, format='mixed', errors='coerce')
                    if not pd.isna(d) and d.weekday() < 5
                }
                new_dates = {row[1] for row in rows}
                dropped = sorted(stored_dates - new_dates)
                if dropped:
                    raise RuntimeError(
                        f"Refusing to replace {isin}: fetched series does not "
                        f"cover {len(dropped)} valid stored date(s) (e.g. "
                        f"{dropped[0]}) — either a truncated response or stored "
                        f"rows that no longer exist upstream. Re-run with "
                        f"--allow-shrink to replace anyway."
                    )
            conn.execute("DELETE FROM prices WHERE isin = ?", (isin,))
            # Collapse any duplicate dates in the fetched batch (e.g. two intraday
            # timestamps that strftime to the same day) instead of tripping the
            # UNIQUE(isin, date) constraint, matching _save_prices.
            conn.executemany(_PRICE_UPSERT + _OVERWRITE_ROW, rows)
            conn.commit()

    def _fetch_ftgo(self, isin: str, start: pd.Timestamp | None = None) -> pd.DataFrame | None:
        start = start if start is not None else self.start_date
        try:
            xid = call_with_retry(
                f"ftgo resolve {isin}", lambda: self._resolve_ftgo(isin)
            )['xid']
            df = call_with_retry(
                f"ftgo prices {isin}",
                lambda: get_historical_prices(
                    xid,
                    start.strftime("%d%m%Y"),
                    self.end_date.strftime("%d%m%Y")
                ),
            )

            if df is not None and not df.empty:
                # Keep the day's bar alongside the close (ADR-0056); a response
                # without bar columns still yields closes.
                df = df.rename(columns=lambda col: str(col).capitalize())
                df['Date'] = pd.to_datetime(df['Date'])
                df = df.set_index('Date')
                return cast(pd.DataFrame, df[['Close', *(c for c in _BAR_SOURCE if c in df)]])
        except ValueError as e:
            # get_xid raises this when the ISIN isn't on FT Markets; fall back
            # to yfinance rather than aborting. Other ValueErrors propagate.
            if "No data found" not in str(e):
                raise
            logger.info(f"ftgo has no data for {isin}, falling back")
        except requests.RequestException as e:
            logger.warning(f"ftgo request failed for {isin} after retries: {e}")
        return None

    @staticmethod
    def _yf_rate_limited(e: Exception) -> bool:
        """yfinance raises non-requests errors for rate limits; match by text."""
        return '429' in str(e) or 'rate limit' in str(e).lower()

    def _fetch_yfinance(
        self, ticker: str, start: pd.Timestamp | None = None
    ) -> tuple[pd.DataFrame, str] | None:
        start = start if start is not None else self.start_date
        try:
            tickers_to_try = [ticker]
            if not any(ticker.endswith(suffix) for suffix in ['.L', '.DE']):
                for suffix in ['.L', '.DE']:
                    tickers_to_try.append(ticker + suffix)

            for t in tickers_to_try:
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore')
                    df = call_with_retry(
                        f"yfinance {t}",
                        lambda t=t: yf.download(t, start=start, end=self.end_date, progress=False),  # type: ignore[misc]
                        retries=2,
                        is_retryable=self._yf_rate_limited,
                    )
                if df is not None and not df.empty:
                    if t != ticker:
                        logger.info(f"yfinance fallback ok: {ticker} -> {t}")
                    return df[['Close']], t
        except Exception as e:  # noqa: BLE001 — yfinance raises arbitrary exception types
            logger.warning(f"yfinance failed for {ticker} after retries: {e}")
        return None

    def _stored_series(self, isin: str) -> pd.DataFrame:
        """Full stored close series for an ISIN (date-indexed, 'close' column)."""
        with closing(sqlite3.connect(self.db_path)) as conn:
            return self._read_series(conn, isin)

    # ------------------------------------------------------------------
    # FX rates (ADR-0010): a daily quote-per-base series per currency pair,
    # mirroring the price fetch/cache/upsert machinery on the fx_rates table.
    # ------------------------------------------------------------------

    def _resolve_fx(self, base: str, quote: str) -> dict[str, str]:
        """Resolve and pin the ftgo xid for an FX spot pair (e.g. EUR/USD).

        Pinned under an ``fx_pairs`` map in the same sidecar as ISIN resolutions
        (ADR-0002) so the currency instrument can't drift as FT Markets search
        ordering changes. Raises ValueError if ftgo has no spot pair for it.
        """
        pair = f"{base}{quote}"
        fx_pairs = self._ftgo_meta.fx_pairs
        if pair in fx_pairs:
            return cast(dict[str, str], fx_pairs[pair])

        matches = get_xid(pair, display_mode="all")  # raises if no matches
        spot = matches[
            (matches["symbol"] == pair) & (matches["asset_class"] == "Currencies")
        ]
        if spot.empty:
            raise ValueError(f"No ftgo FX spot rate for {pair}")
        resolved = {"xid": str(spot.iloc[0]["xid"]), "symbol": pair}
        fx_pairs[pair] = resolved
        self._save_currency_meta()
        logger.info(f"pinned ftgo FX resolution {pair} -> xid {resolved['xid']}")
        return resolved

    def _fetch_fx_ftgo(
        self, base: str, quote: str, start: pd.Timestamp | None = None
    ) -> pd.DataFrame | None:
        start = start if start is not None else self.start_date
        try:
            xid = call_with_retry(
                f"ftgo resolve {base}{quote}", lambda: self._resolve_fx(base, quote)
            )["xid"]
            df = call_with_retry(
                f"ftgo fx {base}{quote}",
                lambda: get_historical_prices(
                    xid, start.strftime("%d%m%Y"), self.end_date.strftime("%d%m%Y")
                ),
            )
            if df is not None and not df.empty:
                df = df.rename(columns={"date": "Date", "close": "Close"})
                df["Date"] = pd.to_datetime(df["Date"])
                df = df.set_index("Date")
                return cast(pd.DataFrame, df[["Close"]])
        except ValueError as e:
            if "No data found" not in str(e):
                raise
            logger.info(f"ftgo has no FX data for {base}{quote}, falling back")
        except requests.RequestException as e:
            logger.warning(f"ftgo FX request failed for {base}{quote} after retries: {e}")
        return None

    def _fetch_fx_yfinance(
        self, base: str, quote: str, start: pd.Timestamp | None = None
    ) -> pd.DataFrame | None:
        start = start if start is not None else self.start_date
        ticker = f"{base}{quote}=X"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                df = call_with_retry(
                    f"yfinance {ticker}",
                    lambda: yf.download(
                        ticker, start=start, end=self.end_date, progress=False
                    ),
                    retries=2,
                    is_retryable=self._yf_rate_limited,
                )
            if df is not None and not df.empty:
                return cast(pd.DataFrame, df[["Close"]])
        except Exception as e:  # noqa: BLE001 — yfinance raises arbitrary exception types
            logger.warning(f"yfinance FX failed for {ticker} after retries: {e}")
        return None

    @staticmethod
    def _fx_rows(
        base: str, quote: str, df: pd.DataFrame
    ) -> list[tuple[str, str, str, float]]:
        """(base, quote, 'YYYY-MM-DD', rate) rows; flattens yfinance's MultiIndex too."""
        rates = df[["Close"]].copy()
        rates.columns = ["rate"]
        rates.index = pd.to_datetime(rates.index).strftime("%Y-%m-%d")
        return [
            (base, quote, str(date), float(rate)) for date, rate in rates["rate"].items()
        ]

    def _save_fx(
        self, base: str, quote: str, df: pd.DataFrame, provisional: str | None = None
    ) -> None:
        rows = self._fx_rows(base, quote, df)
        # Same incremental contract as prices: keep stored rates and add new dates
        # by default, but overwrite from the provisional last stored day on
        # (ADR-0058); --force overwrites every matching date.
        insert = "INSERT INTO fx_rates (base, quote, date, rate) VALUES (?, ?, ?, ?) "
        overwrite = "ON CONFLICT(base, quote, date) DO UPDATE SET rate = excluded.rate"
        keep = "ON CONFLICT(base, quote, date) DO NOTHING"
        with closing(sqlite3.connect(self.db_path)) as conn:
            if self.force_refresh:
                conn.executemany(insert + overwrite, rows)
            else:
                settled = [row for row in rows if provisional is None or row[2] < provisional]
                fresh = [row for row in rows if provisional is not None and row[2] >= provisional]
                conn.executemany(insert + keep, settled)
                conn.executemany(insert + overwrite, fresh)
            conn.commit()

    def _fx_stored(self, base: str, quote: str) -> pd.DataFrame:
        """Date-indexed stored rate series for a pair ('rate' column)."""
        with closing(sqlite3.connect(self.db_path)) as conn:
            df = pd.read_sql_query(
                "SELECT date, rate FROM fx_rates WHERE base = ? AND quote = ? ORDER BY date",
                conn,
                params=(base, quote),
                index_col="date",
            )
        df.index = pd.to_datetime(df.index, format="mixed", errors="coerce")
        return df[df.index.notna()]

    def _is_fx_cached(
        self, base: str, quote: str
    ) -> tuple[bool, pd.DataFrame | None]:
        if self.force_refresh:
            return False, None
        df = self._fx_stored(base, quote)
        if df.empty:
            return False, None
        if not self._past_end(df.index):
            return False, df  # existing rates still returned for incremental
        return True, df

    @classmethod
    def _fx_summary(cls, base: str, quote: str, source: str, df: pd.DataFrame,
                    new: int | None = None, replaced: int = 0) -> str:
        span = f"{df.index.min():%Y-%m-%d} to {df.index.max():%Y-%m-%d}"
        changes = cls._changes(new, replaced, len(df))
        return f"{base}/{quote} — {source} - {changes} - {span}"

    def _needed_fx_quotes(self) -> set[str]:
        """Distinct non-base quote currencies of the currently-held ISINs.

        Sourced from the pinned ftgo resolution's ``currency`` (the currency the
        stored close is actually in), never ``fund_currency`` — the two diverge
        (ADR-0010).
        """
        quotes: set[str] = set()
        for isin in portfolio_isins(self.db_path):
            pinned = self._ftgo_meta.funds.get(isin)
            currency = pinned.get("currency") if pinned is not None else None
            if currency and currency != BASE_CURRENCY:
                quotes.add(currency)
        return quotes

    def _refresh_fx(self) -> None:
        """Refresh the daily FX series for every currency the held portfolio needs."""
        for quote in sorted(self._needed_fx_quotes()):
            if quote in UNSUPPORTED_FX_CURRENCIES:
                raise ValueError(
                    f"held ETF priced in {quote} (pence) has no EUR FX rule yet — "
                    f"needs GBP normalization; not supported (ADR-0010)"
                )
            self._refresh_fx_pair(BASE_CURRENCY, quote)

    def _refresh_fx_pair(self, base: str, quote: str) -> None:
        cached, existing = self._is_fx_cached(base, quote)
        if cached and existing is not None and not existing.empty:
            logger.info(self._fx_summary(base, quote, "cache", existing))
            return

        have_existing = existing is not None and not existing.empty
        since = provisional = None
        if have_existing and not self.force_refresh:
            assert existing is not None
            since = self._request_start(existing.index)
            provisional = self._day(existing.index.max())

        df = self._fetch_fx_ftgo(base, quote, since)
        source = "ftgo"
        if (df is None or df.empty) and self.fallback:
            df = self._fetch_fx_yfinance(base, quote, since)
            source = "yfinance"

        if df is not None and not df.empty:
            self._save_fx(base, quote, df, provisional)
            stored = self._fx_stored(base, quote)
            new, replaced = self._delta(existing, stored, 'rate')
            logger.info(self._fx_summary(base, quote, source, stored, new, replaced))
        elif have_existing:
            assert existing is not None
            logger.info(self._fx_summary(base, quote, "cache", existing))
        else:
            logger.warning(f"✗ {base}/{quote} — all FX sources failed")

    def fetch(self, isin: str | None = None) -> pd.DataFrame:
        """Fetch data for specific ISIN or all ETFs and persist to the DB."""

        etfs: Mapping[str, ETFDefinition | None]
        if isin:
            etfs = {isin: self.etf_universe.get(isin)}
            if not etfs[isin]:
                raise ValueError(f"ISIN {isin} not in config")
        else:
            etfs = self.etf_universe

        data_dict = {}
        for etf_isin, etf in etfs.items():
            if not etf:
                continue

            cached, existing = self._is_cached(etf_isin)
            if cached and existing is not None and not existing.empty:
                logger.info(self._summary(etf_isin, etf.name, "cache", existing,
                                          bars=self._bar_count(etf_isin)))
                data_dict[etf_isin] = existing['close']
                continue

            # Incremental: only pull dates after what we already have, unless
            # --force (re-download the full range and overwrite) or --backfill
            # (re-read the full range to attach bars to stored days).
            have_existing = existing is not None and not existing.empty
            if self.backfill and not have_existing:
                logger.warning(f"✗ {etf_isin} {etf.name} — nothing stored to backfill; "
                               "run 'e1f fetch' first")
                continue
            since = provisional = None
            if have_existing and not self.force_refresh and not self.backfill:
                assert existing is not None
                # Re-read the last stored day, which the save overwrites as
                # provisional (ADR-0058), with start < end even when it is today.
                since = self._request_start(existing.index)
                provisional = self._day(existing.index.max())

            fetched: tuple[str, str | None] | None = None
            # ftgo resolves by ISIN (a single, pinned security), so try it once.
            df = self._fetch_ftgo(etf_isin, since)
            if df is not None and not df.empty:
                if self.replace:
                    self._replace_prices(etf_isin, df)
                else:
                    self._save_prices(etf_isin, df, provisional)
                fetched = ("ftgo", self._ftgo_meta.funds.get(etf_isin, {}).get('symbol'))
            elif self.fallback:
                # yfinance is ticker-based; try each configured ticker.
                for i, ticker in enumerate(etf.tickers):
                    if i > 0:
                        time.sleep(0.5)
                    result = self._fetch_yfinance(ticker, since)
                    if result is not None:
                        df, actual_ticker = result
                        if self.replace:
                            self._replace_prices(etf_isin, df)
                        else:
                            self._save_prices(etf_isin, df, provisional)
                        fetched = ("yfinance", actual_ticker)
                        break

            if fetched:
                source, label = fetched
                full = self._stored_series(etf_isin)
                new, replaced = self._delta(existing, full, 'close')
                logger.info(self._summary(
                    etf_isin, etf.name, source, full, label, new, replaced,
                    bars=self._bar_count(etf_isin)))
                data_dict[etf_isin] = full['close']
            elif have_existing:
                assert existing is not None
                # Nothing new upstream; keep what's already stored.
                logger.info(self._summary(etf_isin, etf.name, "cache", existing,
                                          bars=self._bar_count(etf_isin)))
                data_dict[etf_isin] = existing['close']
            else:
                logger.warning(f"✗ {etf_isin} {etf.name} — all sources failed")

        if not data_dict:
            raise RuntimeError("No data fetched")

        # Keep the daily FX series for the held portfolio current alongside a
        # bulk price fetch (ADR-0010). Targeted single-ISIN fetches and --replace
        # repairs carry an ISIN, so the FX refresh is skipped for them.
        if isin is None:
            self._refresh_fx()

        combined = pd.DataFrame(data_dict)
        combined = combined.sort_index().ffill().dropna()

        dt_index = cast(pd.DatetimeIndex, combined.index)
        if dt_index.tz is not None:
            combined.index = dt_index.tz_localize(None)

        return combined


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="e1f fetch",
        description="Populate the SQLite price DB for the ETF universe",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Fetch price data for all ETFs in the config
  e1f fetch

  # Fetch a single ETF
  e1f fetch IE00BM67HK77

  # Force a re-download, ignoring the cache
  e1f fetch --force

  # Repair one or more ETFs by atomically replacing their stored series.
  # Deletes stored rows first; refuses to shrink the series (a sign of a
  # truncated response) unless --allow-shrink is also given.
  e1f fetch IE00BM67HK77 --replace
  e1f fetch --replace --portfolio

  # Re-read the full ftgo history and attach the daily open/high/low/volume bar
  # to stored days that lack one; no close changes and no day is added.
  e1f fetch --backfill
        """
    )

    parser.add_argument('isin', nargs='?', help='ISIN to fetch (all if omitted)')
    parser.add_argument('--config', '-c', default=DEFAULT_CONFIG, help='Config file path')
    parser.add_argument('--db', '-d', default=DEFAULT_DB, help='Database file path')
    parser.add_argument('--start', '-s', default=DEFAULT_START_DATE, help='Start date')
    refresh_group = parser.add_mutually_exclusive_group()
    refresh_group.add_argument('--force', '-f', action='store_true', help='Force refresh')
    refresh_group.add_argument(
        '--replace',
        action='store_true',
        help="Replace complete stored series after a successful fetch (one ISIN, --portfolio, or all)",  # noqa: E501
    )
    refresh_group.add_argument(
        '--backfill',
        action='store_true',
        help='Attach daily bars from ftgo to stored days; changes no close, adds no day',
    )
    parser.add_argument(
        '--allow-shrink',
        action='store_true',
        help='With --replace, permit dropping stored dates from the series',
    )
    parser.add_argument('--fallback', action='store_true',
                        help='Fall back to yfinance when ftgo has no data')
    parser.add_argument('--currency-meta', default=DEFAULT_CURRENCY_META,
                        help='Pinned ftgo resolution / currency sidecar path')
    parser.add_argument(
        '--portfolio',
        action='store_true',
        help='Fetch only ETFs with an open position in the portfolio',
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s'
    )
    # ftgo logs its own progress using the DDMMYYYY strings it requires;
    # quiet it and emit our own yyyy-mm-dd lines instead.
    logging.getLogger("ftgo").setLevel(logging.WARNING)
    # yfinance emits ERROR-level messages for each failed ticker attempt in its
    # retry loop; these are expected when falling back to .L/.DE suffixes.
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    args = _build_parser().parse_args(argv)

    if args.allow_shrink and not args.replace:
        print("✗ Error: --allow-shrink only applies with --replace")
        return 1

    if args.portfolio and args.isin:
        print("✗ Error: --portfolio cannot be combined with an explicit ISIN")
        return 1

    if args.backfill and args.fallback:
        print("✗ Error: --backfill reads daily bars from ftgo only; drop --fallback")
        return 1

    try:
        extractor = DataExtractor(
            config_path=args.config,
            db_path=args.db,
            start_date=args.start,
            force_refresh=args.force,
            replace=args.replace,
            allow_shrink=args.allow_shrink,
            fallback=args.fallback,
            currency_meta_path=args.currency_meta,
            backfill=args.backfill,
        )
        if args.portfolio:
            isins = portfolio_isins(args.db)
            if not isins:
                print("✗ Error: no open portfolio positions found")
                return 1
            extractor.etf_universe = {
                k: v for k, v in extractor.etf_universe.items() if k in isins
            }
        prices = extractor.fetch(args.isin)
        logger.info(
            f"Fetched {len(prices.columns)} ETFs, {len(prices)} observations "
            f"({prices.index.min():%Y-%m-%d} to {prices.index.max():%Y-%m-%d})"
        )
    except Exception as e:  # noqa: BLE001 — CLI top-level; all errors become exit code 1
        print(f"✗ Error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
