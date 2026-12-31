import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.models import CryptoBalanceSnapshot, CryptoWallet, Investment, PlatformCash
from app.services.crypto_service import CryptoService, WalletSyncError
from app.services.holdings_service import HoldingsService
from app.services.trading212_service import Trading212Service
from app.utils.price_fetcher import PriceFetcher


def test_cash_contributes_to_value_only(db, test_user_id):
    for platform in ("Cash", "Degiro", "Trading212 GIA"):
        db.add(PlatformCash(user_id=test_user_id, platform=platform, cash_balance=100))
    db.commit()
    service = HoldingsService(db, test_user_id)
    summary = service.get_portfolio_summary()
    assert summary["total_value"] == 300
    assert summary["total_pl"] == 0
    assert all(platform["total_pl"] == 0 for platform in summary["platforms"])

    db.add(Investment(user_id=test_user_id, platform="Degiro", name="Fund",
                      holdings=1, current_price=110, amount_spent=100))
    db.commit()
    summary = service.get_portfolio_summary()
    assert (summary["total_value"], summary["total_pl"], summary["total_pl_percent"]) == (410, 10, 10)


@pytest.mark.parametrize("old_price, expected_price", [(9, 9), (0, 5)])
def test_manual_purchase_matches_symbol_and_protects_price(client, db, test_user_id, old_price, expected_price):
    db.add(Investment(user_id=test_user_id, platform="Degiro", name="Original", symbol="ABC",
                      holdings=2, average_buy_price=3, amount_spent=0, current_price=old_price))
    db.commit()
    response = client.post("/holdings/", json={
        "platform": "Degiro", "name": "Renamed", "symbol": "abc", "holdings": 1,
        "amount_spent": 5, "average_buy_price": 5, "current_price": 5,
    })
    assert response.status_code == 200
    row = db.query(Investment).one()
    assert (row.holdings, row.amount_spent, row.current_price) == (3, 11, expected_price)


@pytest.fixture
def broker(db, test_user_id, monkeypatch):
    service = HoldingsService(db, test_user_id)
    summary = {
        "id": "123", "currency": "GBP", "totalValue": 105,
        "investments": {"currentValue": 100}, "cash": {"availableToTrade": 5},
    }
    positions = [{"ticker": "TEST_EQ", "currency": "GBP", "quantity": 10,
                  "averagePrice": 9, "currentPrice": 10}]
    monkeypatch.setattr(Trading212Service, "fetch_portfolio", lambda self: positions)
    monkeypatch.setattr(Trading212Service, "fetch_account_summary", lambda self: summary)
    asyncio.run(service.sync_trading212_investments("key", "secret", save_credentials=True))
    return service, summary, positions


def test_connected_platform_cannot_be_renamed_merged_or_deleted(client, broker, db):
    service, _, _ = broker
    for old, new in (("Trading212 ISA", "Retirement"), ("Other", "Trading212 ISA")):
        response = client.post("/holdings/platform/rename", params={"old_name": old, "new_name": new})
        assert response.status_code == 409
    assert client.delete("/holdings/platform/Trading212%20ISA").status_code == 409
    asyncio.run(service.sync_trading212_investments("key", "secret"))
    assert db.query(Investment).one().platform == "Trading212 ISA"
    assert service.get_portfolio_summary()["total_value"] == 105


@pytest.mark.parametrize("failure", [
    "empty", "missing_total", "missing_cash", "foreign_currency", "changed_id",
    "duplicate_symbol", "invalid_quantity", "nan", "missing_price", "missing_fx", "unavailable",
])
def test_unverified_broker_data_preserves_previous_values(broker, db, failure, monkeypatch):
    service, summary, positions = broker
    if failure == "empty":
        positions.clear()
    elif failure == "missing_total":
        del summary["totalValue"]
    elif failure == "missing_cash":
        del summary["cash"]
    elif failure == "foreign_currency":
        summary["currency"] = "EUR"
    elif failure == "changed_id":
        summary["id"] = "456"
    elif failure == "duplicate_symbol":
        positions[0]["quantity"] = 5
        positions.append(dict(positions[0]))
    elif failure == "invalid_quantity":
        positions[0]["quantity"] = 0
    elif failure == "nan":
        positions[0]["currentPrice"] = float("nan")
    elif failure == "missing_price":
        del positions[0]["currentPrice"]
    elif failure == "missing_fx":
        positions[0].update(currency="USD", ppl=10)
        monkeypatch.setattr(PriceFetcher, "get_usd_to_gbp_rate", lambda self: None)
    else:
        positions.clear()
        monkeypatch.setattr(Trading212Service, "fetch_account_summary", Mock(side_effect=ValueError("429")))
    with pytest.raises(ValueError):
        asyncio.run(service.sync_trading212_investments("key", "secret"))
    assert db.query(Investment).one().holdings == 10
    assert db.query(PlatformCash).one().cash_balance == 5
    assert service.get_trading212_credentials()["account_id"] == "123"


def test_missing_small_position_cannot_pass_market_move_tolerance(broker, db):
    service, _, positions = broker
    positions[0].update(ticker="OTHER_EQ", currentPrice=9.9)
    with pytest.raises(ValueError, match="validation failed"):
        asyncio.run(service.sync_trading212_investments("key", "secret"))
    assert db.query(Investment).one().symbol == "TEST"


def test_verified_liquidation_can_clear_positions(broker, db):
    service, summary, positions = broker
    positions.clear()
    summary["investments"]["currentValue"] = 0
    summary["cash"]["availableToTrade"] = 105
    asyncio.run(service.sync_trading212_investments("key", "secret"))
    assert db.query(Investment).count() == 0
    assert db.query(PlatformCash).one().cash_balance == 105


@pytest.mark.parametrize("endpoint", ["config", "import"])
def test_duplicate_account_is_rejected_even_with_a_different_key(client, broker, db, monkeypatch, endpoint):
    monkeypatch.setattr("app.routers.holdings.require_remote_data_enabled", lambda: None)
    response = client.post(f"/holdings/{endpoint}/trading212", json={
        "api_key_id": "second", "api_secret_key": "second", "account_type": "gia",
    })
    assert response.status_code == 400
    assert db.query(Investment).one().platform == "Trading212 ISA"
    assert broker[0].get_trading212_credentials("gia") is None


def test_rate_limit_does_not_retry_other_endpoint_or_environment(monkeypatch):
    request = Mock(return_value=SimpleNamespace(status_code=429))
    monkeypatch.setattr("app.services.trading212_service.requests.get", request)
    with pytest.raises(ValueError, match="rate limit"):
        Trading212Service("key", "secret").fetch_portfolio()
    request.assert_called_once()


@pytest.mark.parametrize("quote", [None, float("nan"), float("inf"), 0, -1])
def test_bad_quote_preserves_amount_and_observation_time(db, test_user_id, monkeypatch, quote):
    observed = datetime(2020, 1, 1)
    db.add(Investment(user_id=test_user_id, platform="Degiro", name="Test", symbol="ABC",
                      holdings=1, current_price=10, last_updated=observed))
    db.commit()
    monkeypatch.setattr(PriceFetcher, "get_multiple_prices_async", AsyncMock(return_value={"ABC": quote}))
    result = asyncio.run(HoldingsService(db, test_user_id).update_all_prices_async())
    assert result == {
        "status": "partial", "updated_count": 0, "failed_count": 1,
        "stale_count": 1, "failed_symbols": ["ABC"],
    }
    row = db.query(Investment).one()
    assert (row.current_price, row.last_updated) == (10, observed)


@pytest.mark.parametrize("quote,expected", [
    ("Price (GBp) 1,234.50", 12.345), ("Price (GBP) 1,234.50", 1234.5),
    ('Price (GBX)</span><span class="value">405</span>', 4.05),
    ("Price</span><span>£1.25</span>", 1.25),
    ("Price (GBP) 1,20", None), ("Price</span><span>125</span>", None),
])
def test_fund_price_requires_explicit_units_and_complete_number(monkeypatch, quote, expected):
    monkeypatch.setattr("app.utils.price_fetcher.requests.get",
                        Mock(return_value=SimpleNamespace(status_code=200, text=quote)))
    monkeypatch.setattr("app.utils.price_fetcher.trafilatura.extract", lambda text: text)
    assert PriceFetcher().scrape_ft_price("example") == expected


def test_missing_manual_valuation_marks_refresh_incomplete(db, test_user_id):
    db.add(Investment(user_id=test_user_id, platform="HL", name="Fund",
                      holdings=10, current_price=0))
    db.commit()
    result = asyncio.run(HoldingsService(db, test_user_id).update_all_prices_async())
    assert result["status"] == "partial" and result["failed_count"] == 1


def test_closed_position_cannot_block_daily_close(db, test_user_id, monkeypatch):
    db.add(Investment(user_id=test_user_id, platform="Degiro", name="Closed", symbol="OLD",
                      holdings=0, current_price=0, last_updated=datetime(2020, 1, 1)))
    db.commit()
    fetch = AsyncMock(return_value={})
    monkeypatch.setattr(PriceFetcher, "get_multiple_prices_async", fetch)
    result = asyncio.run(HoldingsService(db, test_user_id).update_all_prices_async())
    fetch.assert_not_awaited()
    assert (result["status"], result["failed_symbols"], result["stale_count"]) == ("success", [], 0)


def test_unreadable_credentials_make_account_incomplete(broker, monkeypatch):
    service, _, _ = broker
    assert service.unavailable_trading212_platforms(service.get_trading212_connections()) == []
    monkeypatch.setattr("app.utils.security.decrypt_value", Mock(side_effect=ValueError))
    connections = service.get_trading212_connections()
    assert connections == []
    assert service.unavailable_trading212_platforms(connections) == ["Trading212 ISA"]


def test_credential_write_failure_cannot_leave_a_partial_sync(broker, db, monkeypatch):
    service, summary, positions = broker
    summary["investments"]["currentValue"] = 120
    summary["totalValue"] = 125
    positions[0]["currentPrice"] = 12
    monkeypatch.setattr("app.utils.security.encrypt_value", Mock(side_effect=ValueError("failed")))
    with pytest.raises(ValueError, match="failed"):
        asyncio.run(service.sync_trading212_investments("new", "secret", save_credentials=True))
    assert db.query(Investment).one().current_price == 10
    assert service.get_trading212_credentials()["api_key_id"] == "key"


def test_quote_basis_is_part_of_cache_key(monkeypatch):
    info = SimpleNamespace(last_price=10, previous_close=9, currency="GBP")
    monkeypatch.setattr(PriceFetcher, "_PRICE_CACHE", {})
    monkeypatch.setattr("app.utils.price_fetcher.yf.Ticker", lambda _: SimpleNamespace(fast_info=info))
    fetcher = PriceFetcher()
    assert fetcher.get_price("FAKE.L") == 10
    assert fetcher.get_price("FAKE.L", use_previous_close=True) == 9
    assert fetcher.get_price("FAKE.L") == 10


def test_no_fabricated_fund_or_fx_quotes(monkeypatch):
    fetcher = PriceFetcher()
    monkeypatch.setattr(PriceFetcher, "_PRICE_CACHE", {})
    monkeypatch.setattr(fetcher, "scrape_ft_price", lambda _: None)
    monkeypatch.setattr(fetcher, "scrape_hl_price", lambda _: None)
    monkeypatch.setattr(fetcher, "scrape_google_currency", lambda: None)
    monkeypatch.setattr("app.utils.price_fetcher.yf.Ticker", Mock(side_effect=TimeoutError))
    assert fetcher.get_price("GB00BYVGKV59") is None
    assert fetcher.convert_usd_to_gbp(100) is None


def _response(address, amount):
    return httpx.Response(200, json={
        "address": address,
        "chain_stats": {"funded_txo_sum": amount, "spent_txo_sum": 0},
        "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0},
    })


@pytest.mark.parametrize("bad_response", [
    httpx.Response(429), httpx.Response(200, json={}), httpx.ReadTimeout("timeout"),
])
def test_partial_wallet_lookup_preserves_previous_balance(db, test_user_id, monkeypatch, bad_response):
    observed = datetime(2020, 1, 1)
    holding = Investment(user_id=test_user_id, platform="Crypto", name="Wallet", symbol="BTC",
                         holdings=1, current_price=100, last_updated=observed)
    wallet = CryptoWallet(investment=holding, xpub="test", last_synced_at=observed)
    db.add(wallet)
    db.commit()
    monkeypatch.setattr(CryptoService, "derive_addresses", lambda self, key: ["one", "two"])
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=[_response("one", 1), bad_response]))
    with pytest.raises(WalletSyncError):
        asyncio.run(CryptoService(db).sync_wallet(wallet))
    assert (wallet.status, wallet.last_synced_at) == ("error", observed)
    assert (holding.holdings, holding.last_updated) == (1, observed)
    assert db.query(CryptoBalanceSnapshot).count() == 0


def test_wallet_connect_only_creates_rows_after_verification(client, db, test_user_id, monkeypatch):
    monkeypatch.setattr("app.routers.crypto.require_remote_data_enabled", lambda: None)
    monkeypatch.setattr(CryptoService, "validate_xpub", lambda self, key: True)
    monkeypatch.setattr(CryptoService, "derive_addresses", lambda self, key: ["test"])
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=[
        httpx.Response(429), _response("test", 100_000_000), _response("test", 100_000_000),
    ]))
    payload = {"user_id": 999, "platform_id": "Crypto", "name": "Wallet", "xpub": "test"}
    assert client.post("/crypto/connect-investment", json=payload).status_code == 502
    assert db.query(Investment).count() == 0
    assert client.post("/crypto/connect-investment", json=payload).status_code == 200
    assert client.post("/crypto/connect-investment", json=payload).status_code == 409
    assert db.query(Investment).one().user_id == test_user_id
    assert db.query(CryptoBalanceSnapshot).one().balance == 1
