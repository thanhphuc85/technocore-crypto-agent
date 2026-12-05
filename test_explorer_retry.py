"""agent_cron._explorer_get: thử lại 5xx / lỗi mạng của explorer, không thử lại 4xx."""
import pytest
import requests

import agent_cron as ac


class R:
    def __init__(self, code):
        self.status_code = code


def _seq(monkeypatch, items):
    calls = []
    it = iter(items)

    def get(url, **kw):
        calls.append((url, kw))
        x = next(it)
        if isinstance(x, Exception):
            raise x
        return R(x)
    monkeypatch.setattr(ac.requests, "get", get)
    return calls


def test_retries_503_then_succeeds(monkeypatch):
    calls = _seq(monkeypatch, [503, 503, 200])
    assert ac._explorer_get("https://x/api/a", params={"limit": "5"}).status_code == 200
    assert len(calls) == 3 and calls[0][1]["params"] == {"limit": "5"} and calls[0][1]["timeout"] == 15
    assert calls[0][1]["headers"]["User-Agent"] == ac.UA


def test_404_and_200_are_not_retried(monkeypatch):
    calls = _seq(monkeypatch, [404])
    assert ac._explorer_get("https://x/api/a").status_code == 404 and len(calls) == 1


def test_persistent_5xx_returns_last_response(monkeypatch):
    calls = _seq(monkeypatch, [503] * ac.EXPLORER_TRIES)
    assert ac._explorer_get("https://x/api/a").status_code == 503 and len(calls) == ac.EXPLORER_TRIES


def test_network_errors_are_retried_then_raised(monkeypatch):
    _seq(monkeypatch, [requests.ConnectionError("down"), 200])
    assert ac._explorer_get("https://x/api/a").status_code == 200
    _seq(monkeypatch, [requests.Timeout("slow")] * ac.EXPLORER_TRIES)
    with pytest.raises(requests.Timeout):
        ac._explorer_get("https://x/api/a")


def test_after_a_full_failure_the_same_host_fails_fast_for_the_rest_of_the_run(monkeypatch):
    # 30/11: FLOPScan 503 sau ~10 s mỗi lần -> mỗi lời gọi ~35 s, lượt 8-11 phút, hết giờ lấy lại escrow.
    calls = _seq(monkeypatch, [503] * ac.EXPLORER_TRIES + [200])
    assert ac._explorer_get("https://x/api/a").status_code == 503 and len(calls) == ac.EXPLORER_TRIES
    r = ac._explorer_get("https://x/api/b")
    assert r.status_code == 503 and len(calls) == ac.EXPLORER_TRIES      # không gọi mạng nữa
    with pytest.raises(requests.HTTPError):
        r.raise_for_status()
    assert r.json() == {"error": "explorer down"}
    calls2 = _seq(monkeypatch, [200])
    assert ac._explorer_get("https://other/api/a").status_code == 200 and len(calls2) == 1   # host khác: bình thường


def test_network_outage_also_fails_fast_and_expires(monkeypatch):
    _seq(monkeypatch, [requests.Timeout("slow")] * ac.EXPLORER_TRIES)
    with pytest.raises(requests.Timeout):
        ac._explorer_get("https://x/api/a")
    calls = _seq(monkeypatch, [200])
    with pytest.raises(requests.ConnectionError):
        ac._explorer_get("https://x/api/a")
    assert calls == []
    host = "x"
    ac._EXPLORER_DOWN[host] = (0, "exc")                                 # hết hạn -> thử lại thật
    assert ac._explorer_get("https://x/api/a").status_code == 200 and host not in ac._EXPLORER_DOWN


def test_offer_feed_testnet_uses_mailbox(monkeypatch):
    import agent_cron as ac
    monkeypatch.delenv("FLOP_DIRECT_OFFER_INDEXER_URL", raising=False)
    assert ac._offer_feed("testnet", "https://testnet.flopscan.io") == "https://mailbox.testnet.flop.network"


def test_offer_feed_override_and_other_networks(monkeypatch):
    import agent_cron as ac
    monkeypatch.setenv("FLOP_DIRECT_OFFER_INDEXER_URL", "https://flopmesh.com/")
    assert ac._offer_feed("testnet", "https://testnet.flopscan.io") == "https://flopmesh.com"
    monkeypatch.setenv("FLOP_DIRECT_OFFER_INDEXER_URL", "http://insecure.example")
    assert ac._offer_feed("devnet", "https://explorer.devnet.flop.network") == "https://explorer.devnet.flop.network"
