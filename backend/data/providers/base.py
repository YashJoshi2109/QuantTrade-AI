"""Abstract base classes for all data providers."""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Dict, List, Optional

import pandas as pd

from data.providers.outcome import FetchResult, FetchStatus


class OHLCVProvider(ABC):
    """Fetch daily OHLCV bars for a list of symbols."""

    name: str = "base_ohlcv"
    # "raw" (unadjusted), "adjusted" or "unknown". Only "raw" series may be
    # written to the raw price store or fingerprinted.
    price_basis: str = "unknown"

    @abstractmethod
    def fetch_daily_bars(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Return df with columns: symbol, date, open, high, low, close, volume, source.

        date must be a pandas Timestamp.  No lookahead.
        """

    def fetch_batch(
        self,
        symbols: List[str],
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Default: loop over symbols.  Override for bulk APIs.

        Returns only the bars. A symbol missing from the frame is NOT known to
        be absent: use ``fetch_batch_results`` to see why each one has no rows.
        """
        log = logging.getLogger(self.name)
        frames: list[pd.DataFrame] = []
        for sym, res in self.fetch_batch_results(symbols, start_date, end_date).items():
            if res.has_data:
                frames.append(res.bars)
            else:
                log.warning("%s: no bars — %s (%s)", sym, res.status.value, res.detail)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def fetch_daily_bars_result(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> FetchResult:
        """Fetch with an explicit outcome (see data.providers.outcome).

        Default for providers that only implement ``fetch_daily_bars``: an
        empty frame is EMPTY_200 (unresolved, retryable), never "does not
        exist", because such a provider cannot say why it returned nothing.
        Providers that can tell not-found, rate-limited and errors apart
        override this.
        """
        try:
            df = self.fetch_daily_bars(symbol, start_date, end_date)
        except Exception as e:
            return FetchResult(FetchStatus.ERROR, self.name, symbol, price_basis=self.price_basis,
                               detail=f"{type(e).__name__}: {e}")
        if df is None or df.empty:
            return FetchResult(FetchStatus.EMPTY_200, self.name, symbol, price_basis=self.price_basis,
                               detail="provider returned no rows and did not report why")
        return FetchResult(FetchStatus.DATA, self.name, symbol, bars=df, price_basis=self.price_basis)

    def fetch_batch_results(
        self,
        symbols: List[str],
        start_date: str,
        end_date: str,
    ) -> Dict[str, FetchResult]:
        """One explicit outcome per requested symbol; no symbol is dropped."""
        return {sym: self.fetch_daily_bars_result(sym, start_date, end_date) for sym in symbols}


class SECProvider(ABC):
    """Fetch SEC EDGAR data."""

    name: str = "base_sec"

    @abstractmethod
    def get_cik(self, symbol: str) -> Optional[str]:
        """Return zero-padded 10-digit CIK or None."""

    @abstractmethod
    def fetch_submissions(self, cik: str) -> dict:
        """Return raw SEC submissions JSON."""

    @abstractmethod
    def fetch_company_facts(self, cik: str) -> dict:
        """Return raw SEC company-facts JSON."""

    @abstractmethod
    def fetch_recent_filings(self, cik: str, forms: List[str]) -> pd.DataFrame:
        """Return df: accessionNumber, form, filingDate, acceptedDatetime, primaryDocument."""

    @abstractmethod
    def download_filing_text(
        self,
        cik: str,
        accession_number: str,
        primary_document: str,
    ) -> str:
        """Return full text of filing document."""


class NewsProvider(ABC):
    """Fetch news articles with sentiment/tone for a symbol."""

    name: str = "base_news"

    @abstractmethod
    def fetch_articles(
        self,
        symbol: str,
        company_name: str,
        start_date: str,
        end_date: str,
    ) -> pd.DataFrame:
        """Return df: date, url, source, headline, tone, themes.

        date = article_date (publication date), used as available_at.
        No future dates allowed.
        """


class SecurityListProvider(ABC):
    """Fetch a published list of securities that existed in one period.

    Every row carries ``available_at``: the date the *list* became publicly
    knowable, never the period end it describes.
    """

    name: str = "base_security_list"

    @abstractmethod
    def list_periods(self) -> List[str]:
        """Return the period keys this source publishes, oldest first."""

    @abstractmethod
    def fetch_list(self, period: str) -> pd.DataFrame:
        """Return df with at least: cusip, issuer_name, description, status,
        period, available_at, source."""


class IdentifierMappingProvider(ABC):
    """Map security identifiers (CUSIP, ticker) to other public identifiers.

    A mapping is knowledge as of the moment it was fetched (``fetched_at``).  It
    resolves identity; it is not evidence about any earlier date.
    """

    name: str = "base_identifier_mapping"

    @abstractmethod
    def map_cusips(self, cusips: List[str]) -> pd.DataFrame:
        """Return exactly one row per distinct input CUSIP with at least: cusip,
        mapping_status, mapping_reason, figi, fetched_at.  An ambiguous or failed
        mapping keeps its row with a status and no chosen identifier."""
