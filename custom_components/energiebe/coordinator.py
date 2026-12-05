"""Data update coordinator for the Energie.be integration."""

from __future__ import annotations

import logging
import re
import ssl
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup, Tag

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .cache import CACHE_VERSION, CachedData, from_json, is_usable, to_json
from .atrias import (
    AtriasError,
    GcvReport,
    async_fetch_gcv,
    create_ssl_context,
    expected_month,
)
from .const import (
    CONF_GOS_EAN,
    CONF_METER_KIND,
    CONF_NETWORK_OPERATOR,
    CONF_PRODUCT,
    CONF_TARIFF_SCHEME,
    CONF_VAT_RATE,
    DEFAULT_PRODUCT,
    DOMAIN,
    FALLBACK_GAS_CONVERSION_FACTOR,
    MAX_SCRAPE_ATTEMPTS,
    RETRY_INTERVAL,
    SUPPLIER,
    UPDATE_INTERVAL,
    URL,
    VREG_NETWORK_PAGE,
    VREG_VTEST_PAGE,
)
from .tariffs import (
    DEFAULT_VAT_RATE,
    TariffComponents,
    TariffError,
    build,
    parse_network_tariffs,
    parse_vtest,
    stale_reasons,
)
from .vreg import NETWORK_PATTERN, VTEST_PATTERN, Asset, VregError, async_load_asset

_LOGGER = logging.getLogger(__name__)
_RETRY_AFTER = RETRY_INTERVAL.total_seconds()

type EnergieBeConfigEntry = ConfigEntry[EnergieBeCoordinator]


@dataclass(frozen=True, kw_only=True)
class EnergieBeData:
    """Everything the sensors read from."""

    electricity: float
    gas_kwh: float
    injection: float
    gas_conversion_factor: float
    gas_conversion_source: str
    # None until the options needed to compute it are set, or while both the
    # fetch and the cache are empty. The five original sensors never depend on
    # it, so a VREG outage cannot take them down.
    tariffs: TariffComponents | None = None
    # Set only when these values came out of the cache rather than off the
    # website, so a stale number is identifiable in the UI and in automations.
    cached_at: datetime | None = None

    @property
    def gas_m3(self) -> float:
        """Gas price per cubic metre."""
        return self.gas_kwh * self.gas_conversion_factor


_ORDER_PATTERN = re.compile(r"order:\s*(-?\d+)")

# The price cards carry no label of their own; the only thing naming a fuel is
# the radio picker beside them, which reads "Elektriciteit | Gas | Zonne-energie".
# energie.be is Dutch only -- it sends lang="nl", ignores Accept-Language and has
# no localised routes -- so there is nothing else to match on. If the wording ever
# changes we fall through to the rendered order and log about it.
_FUEL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "electricity": ("elektriciteit",),
    "gas_kwh": ("gas",),
    "injection": ("zonne", "injectie"),
}

# The one element that only the tariff page carries. Its absence means the
# instance served us some other page, which is a different fault from markup we
# cannot parse -- worth another roll of the dice rather than a day of waiting.
_TARIFF_MARKER = "app-fair-price-item"

_SCRAPE_HOST = urlparse(URL).hostname or ""

_STALE_ISSUE = "stale_tariffs"

# A tariff outside this band means we read the wrong element, or the page
# stopped quoting c€/kWh. Either way, better to fail than to publish it.
_MAX_PLAUSIBLE_PRICE = 5.0


@dataclass(frozen=True)
class _Card:
    """One price card, keyed by the position the page actually renders it at."""

    order: int
    value: float


def _fuel_for(label: str) -> str | None:
    """Map a switch-button label onto one of our keys."""
    folded = label.casefold()
    for key, keywords in _FUEL_KEYWORDS.items():
        if any(keyword in folded for keyword in keywords):
            return key
    return None


def _price_element(item: Tag) -> Tag | None:
    """Return the div holding one card's variable tariff.

    A card renders three figures in the same ``ui-large`` class -- the
    "% goedkoper" badge, the variable tariff and the yearly standing charge --
    so key on the label sitting beside the number, not on the class alone.
    """
    for label in item.find_all("div", class_="d-inline-block"):
        if "kwh" not in label.get_text().casefold():
            continue
        parent = label.parent
        if isinstance(parent, Tag):
            value = parent.find("div", class_="ui-large")
            if isinstance(value, Tag):
                return value
    return None


def _cards(soup: BeautifulSoup) -> list[_Card]:
    """Read every price card, keyed by the position the page lays it out at.

    DOM order and the CSS ``order`` property are allowed to disagree -- the
    latter is what the page actually lays out, so rank on it and hand back
    contiguous positions that the fuel labels can be indexed against.
    """
    found: list[tuple[int, int, float]] = []
    for index, item in enumerate(soup.find_all("app-fair-price-item")):
        element = _price_element(item)
        if not isinstance(element, Tag):
            continue
        try:
            # Tariffs are rendered as c€/kWh, e.g. " 18,77 ".
            value = float(element.get_text().strip().replace(",", ".")) / 100
        except ValueError:
            continue
        match = _ORDER_PATTERN.search(str(item.get("style") or ""))
        found.append((int(match.group(1)) if match else index, index, value))

    found.sort(key=lambda entry: (entry[0], entry[1]))
    return [
        _Card(order=position, value=value)
        for position, (_, _, value) in enumerate(found)
    ]


def _labels(soup: BeautifulSoup) -> list[str]:
    """Read the fuel names from the radio picker, in the order it shows them.

    Scoped to the tariff section: the page carries a second, unrelated picker
    ("Particulier | Professioneel") that must not shift the fuel indices.
    """
    section = soup.find("app-fair-price")
    if not isinstance(section, Tag):
        return []
    return [
        element.get_text().strip()
        for element in section.find_all(class_="radio-label")
    ]


def _parse_prices(html: str) -> dict[str, float]:
    """Pull the tariffs off the Energie.be tariff page.

    Runs in the executor: this parses roughly 800 kB of markup, which is far too
    much blocking work to do on the event loop.
    """
    soup = BeautifulSoup(html, "html.parser")
    cards = _cards(soup)
    by_order = {card.order: card.value for card in cards}

    # Preferred: the switch button names each fuel, and its Nth entry belongs to
    # the card rendered at order N.
    prices = {
        fuel: by_order[index]
        for index, label in enumerate(_labels(soup))
        if (fuel := _fuel_for(label)) and index in by_order
    }

    if prices.keys() != _FUEL_KEYWORDS.keys():
        # No usable labels. Fall back to the rendered order, which is still what
        # the page lays out even when the markup order changes, but say so --
        # this is the assumption we cannot verify.
        if not {0, 1, 2} <= by_order.keys():
            raise UpdateFailed(
                f"Could not identify the tariffs on {URL}: "
                f"orders={sorted(by_order)}, labels={_labels(soup)}"
            )
        _LOGGER.warning(
            "Could not match the Energie.be tariffs by name (labels=%s); "
            "falling back to the rendered card order",
            _labels(soup),
        )
        prices = {
            "electricity": by_order[0],
            "gas_kwh": by_order[1],
            "injection": by_order[2],
        }

    for fuel, value in prices.items():
        if not 0 < value < _MAX_PLAUSIBLE_PRICE:
            raise UpdateFailed(f"Implausible {fuel} tariff on {URL}: {value} €/kWh")

    return prices


class EnergieBeCoordinator(DataUpdateCoordinator[EnergieBeData]):
    """Fetch the Energie.be tariffs once on behalf of every sensor."""

    config_entry: EnergieBeConfigEntry

    def __init__(self, hass: HomeAssistant, entry: EnergieBeConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self._session = async_get_clientsession(hass)
        self._ssl_context: ssl.SSLContext | None = None
        self._gcv: GcvReport | None = None
        self._vtest: Asset | None = None
        self._network: Asset | None = None
        self._tariffs: TariffComponents | None = None
        self._store: Store[dict] = Store(hass, CACHE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._cached: CachedData | None = None

    async def async_restore(self) -> None:
        """Load the last good tariffs, before the first refresh needs them.

        Called from async_setup_entry: the first refresh raises
        ConfigEntryNotReady when it fails, which would leave the user with no
        entities at all, so the cache has to be in hand before it runs.
        """
        self._cached = from_json(await self._store.async_load())
        if self._cached is not None:
            self._tariffs = self._cached.tariffs
            _LOGGER.debug(
                "Restored the tariffs scraped at %s", self._cached.scraped_at
            )

    async def _async_update_data(self) -> EnergieBeData:
        """Scrape the tariffs and pair them with the current conversion factor."""
        cached_at: datetime | None = None
        try:
            prices = await self._async_scrape_prices()
        except UpdateFailed:
            # The site is serving something else. A price from earlier this
            # month is still the tariff in force -- see cache.is_usable -- and
            # is worth far more than every sensor going unavailable.
            if (fallback := self._usable_cache()) is None:
                raise
            _LOGGER.warning(
                "Could not read the tariffs; serving the values scraped at %s",
                fallback.scraped_at,
            )
            prices = {
                "electricity": fallback.electricity,
                "gas_kwh": fallback.gas_kwh,
                "injection": fallback.injection,
            }
            cached_at = fallback.scraped_at

        factor, source = await self._async_conversion_factor()
        data = EnergieBeData(
            **prices,
            gas_conversion_factor=factor,
            gas_conversion_source=source,
            tariffs=await self._async_tariff_components(),
            cached_at=cached_at,
        )
        if cached_at is None:
            self._async_save(data)
        return data

    def _usable_cache(self) -> CachedData | None:
        """Return the cached values if they are still the tariff in force."""
        if self._cached is None:
            return None
        return self._cached if is_usable(self._cached, dt_util.now()) else None

    def _async_save(self, data: EnergieBeData) -> None:
        """Remember a successful scrape for the next restart."""
        cached = CachedData(
            electricity=data.electricity,
            gas_kwh=data.gas_kwh,
            injection=data.injection,
            scraped_at=dt_util.now(),
            tariffs=data.tariffs,
        )
        self._cached = cached
        # Delayed: the daily tick has no reason to block on a disk write. The
        # closure holds this record, not the attribute, so a later update
        # cannot change what this save writes.
        self._store.async_delay_save(lambda: to_json(cached), 10)

    async def _async_tariff_components(self) -> TariffComponents | None:
        """Return the cost components on top of the energy price.

        Never fails the update. The scraped tariffs and the gas sensors do not
        depend on VREG, and taking five working sensors down because a
        regulator's web server was slow would be a worse outage than a stale
        all-in price -- the same reasoning as the Atrias conversion factor
        below. A fetch that fails keeps the last known components; with nothing
        cached, the all-in sensor is simply unavailable.
        """
        operator = self.config_entry.options.get(CONF_NETWORK_OPERATOR)
        if not operator:
            return None

        try:
            self._vtest = await async_load_asset(
                self._session,
                page_url=VREG_VTEST_PAGE,
                pattern=VTEST_PATTERN,
                cached=self._vtest,
                today=dt_util.now().date(),
            )
            self._network = await async_load_asset(
                self._session,
                page_url=VREG_NETWORK_PAGE,
                pattern=NETWORK_PATTERN,
                cached=self._network,
                today=dt_util.now().date(),
            )
            options = self.config_entry.options
            self._tariffs = build(
                network=parse_network_tariffs(
                    self._network.sheets,
                    operator=operator,
                    meter_kind=options.get(CONF_METER_KIND, "digital"),
                    scheme=options.get(CONF_TARIFF_SCHEME, "single"),
                ),
                vtest=parse_vtest(
                    self._vtest.sheets,
                    supplier=SUPPLIER,
                    product=options.get(CONF_PRODUCT, DEFAULT_PRODUCT),
                    month=dt_util.now().date(),
                ),
                vat_rate=float(options.get(CONF_VAT_RATE, DEFAULT_VAT_RATE)),
            )
        except (VregError, TariffError) as err:
            _LOGGER.warning(
                "Could not refresh the tariff components: %s%s",
                err,
                " (keeping the last known values)" if self._tariffs else "",
            )

        self._async_check_staleness()
        return self._tariffs

    def _async_check_staleness(self) -> None:
        """Raise a repair when a source has stopped being refreshed.

        Silence is the failure mode worth designing against here: a number that
        is two years old looks exactly like a number that is right.
        """
        if self._tariffs is None:
            return
        reasons = stale_reasons(self._tariffs, today=dt_util.now().date())
        if not reasons:
            async_delete_issue(self.hass, DOMAIN, _STALE_ISSUE)
            return
        async_create_issue(
            self.hass,
            DOMAIN,
            _STALE_ISSUE,
            is_fixable=False,
            severity=IssueSeverity.WARNING,
            translation_key="stale_tariffs",
            translation_placeholders={"reasons": " ".join(reasons)},
        )

    async def _async_scrape_prices(self) -> dict[str, float]:
        """Fetch and parse the Energie.be tariff page."""
        html = await self._async_fetch_tariff_page()
        return await self.hass.async_add_executor_job(_parse_prices, html)

    async def _async_fetch_tariff_page(self) -> str:
        """Return the tariff page, reasking until an instance serves it.

        See MAX_SCRAPE_ATTEMPTS: the site load-balances across instances whose
        caches hold each other's pages, so asking again is the only way through
        -- but only if we shed the affinity cookie first, otherwise every retry
        goes back to the same instance and gets the same wrong page.
        """
        for attempt in range(1, MAX_SCRAPE_ATTEMPTS + 1):
            self._session.cookie_jar.clear_domain(_SCRAPE_HOST)
            try:
                async with self._session.get(
                    URL, timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    response.raise_for_status()
                    html = await response.text()
            except TimeoutError as err:
                raise UpdateFailed(
                    f"Timeout fetching {URL}", retry_after=_RETRY_AFTER
                ) from err
            except aiohttp.ClientError as err:
                raise UpdateFailed(
                    f"Error fetching {URL}: {err}", retry_after=_RETRY_AFTER
                ) from err

            if _TARIFF_MARKER in html:
                if attempt > 1:
                    _LOGGER.debug(
                        "Got the Energie.be tariff page on attempt %s of %s",
                        attempt,
                        MAX_SCRAPE_ATTEMPTS,
                    )
                return html

        # Every instance we reached served something else. That is the site
        # misbehaving rather than markup we need to relearn, so come back in
        # half an hour instead of waiting for tomorrow's slot.
        raise UpdateFailed(
            f"{URL} served a page without {_TARIFF_MARKER} on all "
            f"{MAX_SCRAPE_ATTEMPTS} attempts",
            retry_after=_RETRY_AFTER,
        )

    async def _async_conversion_factor(self) -> tuple[float, str]:
        """Return the m³ conversion factor and where it came from."""
        ean = self.config_entry.options.get(CONF_GOS_EAN)
        if not ean:
            return FALLBACK_GAS_CONVERSION_FACTOR, "Belgian average (no station set)"

        if (report := await self._async_gcv_report()) and (station := report.station(ean)):
            return station.value, f"{station.name} ({report.month})"

        return FALLBACK_GAS_CONVERSION_FACTOR, "Belgian average (Atrias unavailable)"

    async def _async_gcv_report(self) -> GcvReport | None:
        """Return the newest calorific values, refetching about once a month."""
        if self._gcv is not None and self._gcv.month == expected_month(
            dt_util.now().date()
        ):
            return self._gcv

        if self._ssl_context is None:
            self._ssl_context = await self.hass.async_add_executor_job(
                create_ssl_context
            )

        try:
            self._gcv = await async_fetch_gcv(
                self._session, self._ssl_context, dt_util.now().date()
            )
        except AtriasError as err:
            # The tariffs are the primary data. A missing conversion factor
            # degrades the m³ sensor to the fallback, it does not fail the
            # update, so keep whatever report we already had.
            _LOGGER.warning("Could not refresh the gas conversion factor: %s", err)

        return self._gcv
