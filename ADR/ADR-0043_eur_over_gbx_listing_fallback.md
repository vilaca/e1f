# ADR-0043 — Prefer the EUR listing (Xetra first), then share-class currency, then USD

**Scope:** ftgo listing pick in `DataExtractor._pick_ftgo_listing`, called by
`_resolve_ftgo`. Does not change pinning (ADR-0002) or FX conversion (ADR-0010).

## Context

FT Markets returns every listing of an ISIN (LSE pence, Xetra EUR, LSE USD,
…), in an order that says nothing about which line is traded. Many UCITS names
carry no currency token (`X MSCI WORLD HEALTH CARE`, `Xtrackers … 1C`), and FT
Markets often lists the LSE **GBX** (pence) line first.

GBX is not an ISO currency ftgo quotes an FX spot pair for (ADR-0010): a held
GBX pin fails conversion rather than mis-scaling by 100. The universe is
UCITS funds valued in EUR, bought through European brokers on their EUR lines
(Xetra, Trade Republic, XTB). An EUR listing is the native quote, needs no FX,
and is the series the book's `Avg paid` is booked against.

A share-class currency taken from the name does not say which line is traded.
`State Street SPDR S&P 500 UCITS ETF USD Accumulating` pinned `SPYL:LSE:USD`
although the Xetra `SPYL:GER:EUR` line was the one bought. The stored closes
were USD converted at an FX rate, and `Last px` and `Chg%` disagreed with the
broker's EUR figures.

## Decision

Pick the first listing that matches, in this order:

1. A listing quoted in the portfolio base currency (`EUR`). Among several EUR
   listings, Xetra (`GER`) first, then ftgo's order.
2. Else a listing quoted in the share-class currency parsed from the fund name
   (`fund_currency_from_name`), when the name has one.
3. Else a listing quoted in `USD`.
4. Else the first listing whose quote currency is not in
   `UNSUPPORTED_FX_CURRENCIES` (`GBX` / `GBp`).
5. Else the first remaining match (GBX only if it is the only line).

Already-pinned sidecar rows are not re-resolved; delete the entry and fetch
again to pick under this rule. A pin is the `symbol`, `currency` **and** `xid`
together: fetch reads the `xid`, so a hand edit must change all three.

## Rationale

- **UCITS / base currency** — European accumulating ETFs in this universe have
  a EUR venue line. Pinning it stores closes already in the valuation currency,
  so `convert_to_eur` is identity, and the close is the one the broker trades.
- **Xetra among EUR lines** — it is the venue the portfolio's brokers fill on,
  and ftgo may list another EUR venue (Amsterdam, Milan) first.
- **Share class before USD** — with no EUR line, the share-class currency keeps
  the true NAV currency; USD is the usual remaining quote and already has an
  FX rule (`EURUSD`). Other overlays (CHF, GBP, …) only win if named in the
  fund name or if neither EUR nor USD exists.
- **Fail-loud stays** — if the only listing is GBX, we still pin it; holding it
  still raises until GBX/GBP support exists. This ADR only stops *choosing*
  GBX when a convertible listing is sitting next to it.

## Consequences

- New ISINs pin an EUR listing when ftgo has one, even when the name says USD.
  Funds with no EUR line pin their named share-class currency, otherwise USD.
- Existing sidecar pins are unchanged until re-resolved. 29 unheld `LSE:USD`
  pins have an EUR listing and would move on re-resolution. The held
  `IE000YYE6WK5` (VanEck Defense, `DFEN:GER:EUR` available) still has its LSE
  USD pin, and the held Invesco funds have only Milan EUR lines.
- A Xetra EUR close differs a few tenths of a percent from the London USD close
  converted at the ECB rate, so re-pinning moves `Last px` slightly.
