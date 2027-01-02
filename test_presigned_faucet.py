"""tools/presign_faucet.py + tools/send_presigned_claim.py: ký sẵn không lưu seed; gửi đúng giờ, giữ nonce khi faucet
bận, thử lại mỗi 20 giây có giới hạn, không gõ lặp khi bị từ chối, nạp lại khi đã chi đủ từ lần nhận trước (không chờ 24 giờ)."""
import importlib.util
import json
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import flop_agent_claim as fac
import flop_gateway


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ps = _load("presign_faucet")
sp = _load("send_presigned_claim")

SEED = "22" * 32
KEY = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(SEED))
ADDR = flop_gateway.wallet_address(KEY)
GEN = fac.DEFAULT_GENESIS
DAY0 = 1_795_910_400                      # 2026-11-29 00:00:00Z
LIMITS = {"faucet": {"status": "open", "agent": {"claimPath": "/v1/testnet/agent-claims"}}}


def _get(url):
    return (200, {"network": "testnet", "genesisHash": GEN}) if url.endswith("/chain") else (200, LIMITS)


def _doc(days=2):
    return ps.build(KEY, ADDR, GEN, ps.slot_times("2026-11-29", days, ps.DEFAULT_SLOTS))


def _post(responses, sent):
    it = iter(responses)

    def post(url, body):
        sent.append(body)
        st, data = next(it)
        return st, data, {}
    return post


# --- ký sẵn ------------------------------------------------------------------------------------------------------

def test_presign_writes_verifiable_signatures_and_no_seed(tmp_path):
    out = tmp_path / "p.json"
    code = ps.main(["--expect", ADDR, "--days", "3", "--out", str(out), "--start", "2026-11-29"],
                   prompt=lambda p: SEED, get=_get, now=DAY0)
    assert code == 0
    raw = out.read_text(encoding="utf-8")
    assert SEED not in raw and SEED.upper() not in raw
    doc = json.loads(raw)
    assert doc["address"] == ADDR and doc["genesis"] == GEN and len(doc["claims"]) == 72          # 3 ngày x 24 giờ
    first = doc["claims"][0]
    assert first["not_before"] == DAY0 + 5 * 60 and first["nonce"] == str(first["not_before"] * 1000)
    gaps = {b["not_before"] - a["not_before"] for a, b in zip(doc["claims"], doc["claims"][1:])}
    assert gaps == {3600}                                       # giờ nào cũng có chữ ký: mở máy lúc nào cũng gửi được
    pub = KEY.public_key()
    for c in doc["claims"]:
        pub.verify(bytes.fromhex(c["signature"][2:]), fac.message(GEN, ADDR, c["nonce"]))
    nonces = [int(c["nonce"]) for c in doc["claims"]]
    assert nonces == sorted(nonces) and len(set(nonces)) == len(nonces)


def test_presign_refuses_wrong_seed_or_wrong_chain(tmp_path):
    out = tmp_path / "p.json"
    assert ps.main(["--expect", "5CFP215CEbCtDduwG1Nzu5rmYXKfHc47wSATUi1oRvrkQnUP", "--out", str(out)],
                   prompt=lambda p: SEED, get=_get, now=DAY0) == 1 and not out.exists()
    bad = lambda url: (200, {"network": "devnet", "genesisHash": GEN})   # noqa: E731
    assert ps.main(["--expect", ADDR, "--out", str(out)], prompt=lambda p: SEED, get=bad, now=DAY0) == 1
    assert not out.exists()


@pytest.mark.parametrize("watch", [False, True])
def test_a_faucet_error_is_retried_at_the_next_burst(watch):
    # 25/12 18:01Z: /chain lỗi tạm -> "chain-mismatch", máy nhà nghỉ 1 giờ.
    for bad, reply in (("/chain", (502, None)), ("/chain", (200, None)), ("/limits", (503, None))):
        sent, st, now = [], {}, DAY0 + 20 * 3600
        out = sp.run(_doc(), st, now, get=lambda u: reply if u.endswith(bad) else _get(u), post=_post([], sent),
                     txs_fn=lambda a: [], watch=watch)
        assert out.startswith("error-read:http") and sent == []
        assert st["next_ts"] == now + sp.WATCH_RETRY           # 01/01 18:02Z: nghỉ 15 phút là mất trọn khung xin 10 phút


# --- gửi theo lịch -----------------------------------------------------------------------------------------------

def test_before_next_ts_nothing_is_called():
    calls = []
    st = {"next_ts": DAY0 + 999999}
    out = sp.run(_doc(), st, DAY0, get=lambda u: calls.append(u), post=None, txs_fn=lambda a: calls.append(a))
    assert out == "wait" and calls == []


def test_sends_latest_due_slot_and_waits_a_day():
    sent, st = [], {}
    now = DAY0 + 20 * 3600                                      # 20:00Z: khung 19:45 đã tới
    ok = (200, {"success": True, "txHash": "0xabc"})
    out = sp.run(_doc(), st, now, get=_get, post=_post([ok], sent), txs_fn=lambda a: [])
    assert out.startswith("claimed") and sent[0]["nonce"] == str((DAY0 + 19 * 3600 + 5 * 60) * 1000)
    assert sent[0]["address"] == ADDR and st["next_ts"] == int(now) + sp.REFILL_RETRY and "pending" not in st


def test_unknown_5xx_retries_every_20s_bounded_then_keeps_the_same_nonce():
    # 5xx không rõ kết quả (không phải faucet_busy): giữ nonce, thử lại có giới hạn ("keep the nonce and repeat").
    sent, naps, st = [], [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "retry_later"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None)
    assert out == "busy-retry-later" and len(sent) == sp.TRIES and naps == [sp.PAUSE_SEC] * (sp.TRIES - 1)
    assert len({b["nonce"] for b in sent}) == 1 and st["pending"] == sent[0]["nonce"]
    assert st["next_ts"] == now + sp.BUSY_WAIT
    sent2 = []                                                  # lượt lịch sau: CÙNG nonce dù đã có khung mới hơn
    sp.run(_doc(), st, now + 3700, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent2),
           txs_fn=lambda a: [])
    assert sent2[0]["nonce"] == sent[0]["nonce"]


def test_busy_faucet_retries_every_20s_bounded_then_takes_the_newest_signature():
    sent, naps, st = [], [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "faucet_busy", "queue": "busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None)
    assert out == "busy-retry-later" and len(sent) == sp.TRIES and naps == [sp.PAUSE_SEC] * (sp.TRIES - 1)
    assert len({b["nonce"] for b in sent}) == 1 and st["pending"] == sent[0]["nonce"]
    assert st["next_ts"] == now + sp.BUSY_WAIT
    sent2 = []                                                  # chưa lần nào tới faucet: đợt sau dùng khung mới nhất
    out2 = sp.run(_doc(), st, now + 3700, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent2),
                  txs_fn=lambda a: [])
    assert out2.startswith("claimed") and int(sent2[0]["nonce"]) > int(sent[0]["nonce"]) and "busy_nonce" not in st


def test_busy_past_the_edge_takes_a_newer_signature_but_edge_busy_keeps_it():
    """llms.txt: queue "busy" -> gửi lại đúng yêu cầu; faucet_busy khác -> nonce có thể đã ghi hỏng, ký nonce cao hơn."""
    now = DAY0 + 20 * 3600 + 6 * 60
    old, new = (str((DAY0 + h * 3600 + 5 * 60) * 1000) for h in (17, 20))
    edge = (503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": 25})
    past = (503, {"reason": "faucet_busy", "retryAfterSeconds": 25})
    ok = (200, {"success": True, "txHash": "0x1"})
    for answers, want in (([edge, edge, ok], [old] * 3), ([edge, past, edge, ok], [old, old, new, new]),
                          ([past, past, ok], [old, new, new]),
                          ([(503, {"reason": "indexer_unavailable"}), (503, {"reason": "signing_held"}), ok], [old] * 3)):
        sent, naps, logs, st = [], [], [], {"pending": old}
        out = sp.run(_doc(), st, now, get=_get, post=_post(list(answers), sent), txs_fn=lambda a: [],
                     sleep=naps.append, log=logs.append)
        assert out.startswith("claimed") and [x["nonce"] for x in sent] == want and "pending" not in st
        assert all(n >= 20 for n in naps) and (old in st["used"]) is True
        assert any("chữ ký mới hơn" in m for m in logs) is (new in want)
    # faucet đã giữ chỗ (grant_pending) cho chữ ký này: không bao giờ đổi
    sent, st = [], {"pending": old}
    sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "grant_pending"}), past, ok], sent),
           txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None)
    assert [x["nonce"] for x in sent] == [old] * 3


def test_busy_nonce_recorded_as_failed_moves_to_the_next_slot_soon():
    # llms.txt 08/12: faucet_busy có thể "record its nonce as failed" -> gửi lại bị từ chối hẳn: không nghỉ 6 giờ.
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    post = _post([(503, {"reason": "faucet_busy"}), (400, {"reason": "nonce_failed"})], sent)
    out = sp.run(_doc(), st, now, get=_get, post=post, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None)
    assert out == "refused:400:nonce_failed" and st["next_ts"] == now + sp.BUSY_WAIT and "busy_nonce" not in st
    sent2 = []
    sp.run(_doc(), st, st["next_ts"], get=_get, txs_fn=lambda a: [],
           post=_post([(200, {"success": True, "txHash": "0x2"})], sent2))
    assert int(sent2[0]["nonce"]) > int(sent[0]["nonce"])     # khung kế tiếp, nonce cao hơn


def test_wallet_level_refusal_after_busy_keeps_its_own_wait():
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    post = _post([(503, {"reason": "faucet_busy"}), (403, {"reason": "agent_spend_missing"})], sent)
    sp.run(_doc(), st, now, get=_get, post=post, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None)
    assert st["next_ts"] == now + 20 + sp.REFUSE_WAIT_BY_REASON["agent_spend_missing"]      # tính từ lúc bị từ chối (sau 20 giây chờ)


def test_never_sends_a_nonce_lower_than_one_already_used():
    # Khung cũ hơn (vẫn trong 6 giờ) chưa dùng nhưng nonce thấp hơn nonce vừa bị faucet_busy -> không gửi.
    st = {"used": [str((DAY0 + 19 * 3600 + 5 * 60) * 1000)]}
    assert sp.pick(_doc(), st, DAY0 + 20 * 3600) is None
    assert sp.pick(_doc(), st, DAY0 + 20 * 3600 + 5 * 60)["nonce"] == str((DAY0 + 20 * 3600 + 5 * 60) * 1000)


def test_transfer_failed_and_spend_missing_retry_sooner_than_six_hours():
    for reason, wait in (("transfer_failed", 60), ("agent_spend_missing", 1800)):
        sent, st = [], {}
        now = DAY0 + 20 * 3600
        out = sp.run(_doc(), st, now, get=_get, txs_fn=lambda a: [], post=_post([(400, {"reason": reason})], sent))
        assert out == f"refused:400:{reason}" and st["next_ts"] == now + wait and sent[0]["nonce"] in st["used"]
    st = {}                                                     # lý do khác không báo giờ: vẫn 6 giờ
    sp.run(_doc(), st, DAY0 + 20 * 3600, get=_get, txs_fn=lambda a: [], post=_post([(400, {"reason": "bad"})], []))
    assert st["next_ts"] == DAY0 + 20 * 3600 + fac.REFUSE_MIN


def test_refusal_is_final_and_honours_retry_after():
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get,
                 post=_post([(429, {"reason": "agent_cooldown", "retryAfterSeconds": 5000})], sent), txs_fn=lambda a: [])
    assert out == "refused:429:agent_cooldown" and len(sent) == 1
    assert st["next_ts"] == now + 5000 and sent[0]["nonce"] in st["used"] and "pending" not in st


def test_recent_grant_on_chain_skips_the_faucet():
    calls = []
    grant = {"hash": "0xg", "method": "batchAll", "section": "utility", "sender": "5CcDr5BcVWGqdyk7EK3S43PPd4E1yTFHPMGjtjqvRLttgXtw",
             "success": True, "timestamp": str((DAY0 + 19 * 3600) * 1000),
             "params": [[{"section": "balances", "method": "transferKeepAlive",
                          "args": {"dest": {"Id": ADDR}, "value": "10,000,000,000,000,000,000"}}]]}
    st = {}
    since = []
    out = sp.run(_doc(), st, DAY0 + 20 * 3600, get=lambda u: calls.append(u), post=None, txs_fn=lambda a: [grant],
                 spend_fn=lambda a, t: since.append(t) or 0.2)
    assert out == "wait-spend:0.200" and calls == [] and st["next_ts"] == DAY0 + 20 * 3600 + sp.SPEND_WAIT
    assert since == [DAY0 + 19 * 3600] and st["last_ok_ts"] == DAY0 + 19 * 3600


def test_refill_is_claimed_within_24h_once_the_last_grant_was_spent():
    # Luật 11/12: "Qualifying refills have no address cooldown" — chi đủ 0.425 FLOP từ lần nhận trước là xin lại ngay.
    grant = {"hash": "0xg", "method": "batchAll", "section": "utility", "sender": "5CcDr5BcVWGqdyk7EK3S43PPd4E1yTFHPMGjtjqvRLttgXtw",
             "success": True, "timestamp": str((DAY0 + 19 * 3600) * 1000),
             "params": [[{"section": "balances", "method": "transferKeepAlive",
                          "args": {"dest": {"Id": ADDR}, "value": "10,000,000,000,000,000,000"}}]]}
    sent, st = [], {}
    now = DAY0 + 20 * 3600 + 10 * 60
    out = sp.run(_doc(), st, now, get=_get, post=_post([(200, {"success": True, "txHash": "0x2"})], sent),
                 txs_fn=lambda a: [grant], spend_fn=lambda a, t: 15.29)
    assert out.startswith("claimed") and len(sent) == 1 and st["next_ts"] == int(now) + sp.REFILL_RETRY


def test_unreadable_explorer_still_claims_and_lets_the_faucet_decide():
    sent, st = [], {"last_ok_ts": DAY0 + 19 * 3600}
    now = DAY0 + 20 * 3600 + 10 * 60
    sp.run(_doc(), st, now, get=_get, post=_post([(200, {"success": True, "txHash": "0x3"})], sent),
           txs_fn=lambda a: None, spend_fn=lambda a, t: None)
    assert len(sent) == 1


def test_paid_since_sums_paid_channels_settled_after_the_grant(monkeypatch):
    rows = [{"paymentStatus": "PAID", "updatedAt": (DAY0 + 100) * 1000, "escrow": str(18 * 10**18)},
            {"paymentStatus": "PAID", "updatedAt": (DAY0 - 100) * 1000, "escrow": str(5 * 10**18)},
            {"paymentStatus": "REFUNDED", "updatedAt": (DAY0 + 200) * 1000, "escrow": str(5 * 10**18)},
            {"paymentStatus": "PAID", "updatedAt": (DAY0 + 300) * 1000, "minerPaid": str(10**18)}]

    class R:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"data": rows}
    monkeypatch.setattr(sp.requests, "get", lambda *a, **k: R())
    assert abs(sp.paid_since(ADDR, DAY0) - (18 * 0.85 + 1.0)) < 1e-9


def test_closed_faucet_or_no_due_slot_waits_without_posting():
    sent = []
    closed = lambda u: (_get(u) if u.endswith("/chain") else (200, {"faucet": {"status": "daily_cap_reached"}}))  # noqa: E731
    st = {}
    assert sp.run(_doc(), st, DAY0 + 20 * 3600, get=closed, post=_post([], sent), txs_fn=lambda a: []) \
        == "faucet-closed:daily_cap_reached" and sent == []
    st2 = {}
    assert sp.run(_doc(), st2, DAY0 + 60, get=_get, post=_post([], sent), txs_fn=lambda a: []) == "no-signature"
    late = DAY0 + 10 * 86400
    assert sp.run(_doc(), {}, late, get=_get, post=_post([], sent), txs_fn=lambda a: []) == "no-signature:file-exhausted"
    assert sent == []


def test_genesis_mismatch_never_posts():
    sent = []
    other = lambda u: (200, {"network": "testnet", "genesisHash": "0x" + "11" * 32}) if u.endswith("/chain") else (200, LIMITS)  # noqa: E731
    assert sp.run(_doc(), {}, DAY0 + 20 * 3600, get=other, post=_post([], sent), txs_fn=lambda a: []) == "chain-mismatch"
    assert sent == []


def test_claim_after_waking_in_the_morning_uses_the_slot_just_passed():
    # Máy ngủ qua đêm, mở lúc 01:22Z: khung 01:05 (17 phút trước) được gửi, không phải khung cũ của tối hôm trước.
    sent = []
    now = DAY0 + 86400 + 3600 + 22 * 60
    sp.run(_doc(), {}, now, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent), txs_fn=lambda a: [])
    assert sent[0]["nonce"] == str((DAY0 + 86400 + 3600 + 5 * 60) * 1000)


def test_dust_transfer_from_a_stranger_is_not_a_faucet_grant():
    # Testnet 29/11 08:32Z: một ví lạ chuyển 0.001 FLOP vào ví agent -> trước đây bị coi là "đã nhận faucet", hoãn 24 giờ.
    dust = {"hash": "0xdust", "method": "transferKeepAlive", "section": "balances",
            "sender": "5DLeyzzMT2jVaN14Vv9xjdeEuTmCFAf9bo72hGh4pL7LHo9h", "success": True,
            "timestamp": str((DAY0 + 19 * 3600) * 1000), "params": [{"Id": ADDR}, "1,000,000,000,000,000"]}
    st = {}
    out = sp.run(_doc(), st, DAY0 + 20 * 3600, get=lambda u: (500, None), post=None, txs_fn=lambda a: [dust])
    assert out != "already-granted" and not st.get("last_ok_ts")


def test_grant_pending_then_429_counts_as_granted(monkeypatch):
    # Testnet 30/11 07:04Z: faucet trả grant_pending (đang xếp hàng cấp) rồi 429 -> 10 FLOP về ví 07:05Z. Trước đây lịch
    # coi là bị từ chối và xin lại (bị từ chối) mỗi giờ suốt 24 giờ.
    monkeypatch.setattr(fac, "BUSY_PAUSE_SEC", 0)
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, sleep=lambda s: None, txs_fn=lambda a: [],
                 post=_post([(503, {"reason": "grant_pending"}), (429, {})], sent))
    assert out == "granted-queued:429" and len(sent) == 2 and sent[0]["nonce"] == sent[1]["nonce"]
    assert st["last_ok_ts"] == now and st["next_ts"] == now + sp.REFILL_RETRY and "pending" not in st


def test_plain_429_without_a_queued_grant_is_still_a_refusal(monkeypatch):
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, sleep=lambda s: None, txs_fn=lambda a: [], post=_post([(429, {})], sent))
    assert out == "refused:429:" and not st.get("last_ok_ts") and st["next_ts"] == now + 3600


def test_cloudflare_html_429_keeps_the_nonce_and_waits(monkeypatch):
    # 01/12 08:38Z: Cloudflare trước faucet trả 429 trang HTML (không JSON) -> yêu cầu chưa tới faucet, không phải từ chối.
    monkeypatch.setattr(fac, "BUSY_PAUSE_SEC", 0)
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, sleep=lambda s: None, txs_fn=lambda a: [],
                 post=_post([(503, {"error": "Faucet busy; retry with the same nonce"}), (429, None)], sent))
    assert out == "edge-rate-limited:429" and len(sent) == 2
    assert st["pending"] == sent[0]["nonce"] and sent[0]["nonce"] not in (st.get("used") or [])
    assert st["next_ts"] == now + sp.EDGE_LIMIT_WAIT + sp.EDGE_MARGIN_SEC and not st.get("last_ok_ts")
    sent2 = []                                                  # lượt sau: CÙNG nonce
    sp.run(_doc(), st, st["next_ts"] + 1, get=_get, txs_fn=lambda a: [],
           post=_post([(200, {"success": True, "txHash": "0x1"})], sent2))
    assert sent2[0]["nonce"] == sent[0]["nonce"]


def test_busy_error_field_is_logged(monkeypatch):
    monkeypatch.setattr(fac, "BUSY_PAUSE_SEC", 0)
    logs, sent = [], []
    sp.run(_doc(), {}, DAY0 + 20 * 3600, get=_get, sleep=lambda s: None, txs_fn=lambda a: [], log=logs.append,
           post=_post([(503, {"error": "Faucet busy; retry with the same nonce"})] * sp.TRIES, sent))
    assert "Faucet busy" in logs[0]


def test_edge_block_wait_counts_from_the_block_not_the_run_start(monkeypatch):
    # 02/12: lượt bắt đầu 10:44:30, bị Cloudflare chặn 10:44:55 (Retry-After 1 giờ) -> hẹn 11:44:31 vẫn còn bị chặn.
    sent, st = [], {}
    now = DAY0 + 20 * 3600

    def post(url, data):
        sent.append(data)
        if len(sent) <= 3:
            return 503, {"error": "Service unavailable"}, {}
        return 429, None, {"Retry-After": "3600"}
    out = sp.run(_doc(), st, now, get=_get, sleep=lambda s: None, txs_fn=lambda a: [], post=post)
    assert out == "edge-rate-limited:429" and len(sent) == 4
    assert st["next_ts"] == now + 3 * sp.PAUSE_SEC + 3600 + sp.EDGE_MARGIN_SEC


# --- làn bất đồng bộ (asyncClaims, 10/12) ------------------------------------------------------------------------

def _get_async(url):
    return (200, {"network": "testnet", "genesisHash": GEN, "asyncClaims": True}) if url.endswith("/chain") \
        else (200, LIMITS)


def _poll(responses, seen):
    it = iter(responses)

    def get_receipt(url, receipt):
        seen.append((url, receipt))
        st, data = next(it)
        return st, data, {}
    return get_receipt


def test_async_lane_sends_async_true_then_polls_the_receipt_until_finalized():
    sent, seen, naps, logs, st = [], [], [], [], {}
    now = DAY0 + 20 * 3600
    post = _post([(202, {"status": "pending", "receipt": "rcpt-SECRET"})], sent)
    polls = _poll([(202, {"status": "pending"}), (200, {"status": "finalized", "txHash": "0xfeed"})], seen)
    out = sp.run(_doc(), st, now, get=_get_async, post=post, txs_fn=lambda a: [], sleep=naps.append,
                 log=logs.append, get_receipt=polls)
    assert sent[0]["async"] is True and out.startswith("claimed-async:finalized")
    assert seen[0] == ("https://faucet.flop.network/v1/testnet/agent-claims/status", "rcpt-SECRET")
    assert "rcpt-SECRET" not in seen[0][0] and not any("rcpt-SECRET" in m for m in logs)   # không vào URL / log
    assert "receipt" not in st and "pending" not in st and st["last_tx"] == "0xfeed"
    assert st["next_ts"] == int(now + sum(naps)) + sp.REFILL_RETRY and all(n >= sp.POLL_MIN_SEC for n in naps)


def test_sync_faucet_does_not_send_async():
    sent, st = [], {}
    sp.run(_doc(), st, DAY0 + 20 * 3600, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent),
           txs_fn=lambda a: [])
    assert "async" not in sent[0]


def test_async_still_pending_keeps_the_receipt_and_next_run_polls_without_posting():
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    polls = _poll([(202, {"status": "pending"})] * sp.POLL_TRIES, [])
    out = sp.run(_doc(), st, now, get=_get_async, post=_post([(202, {"status": "pending", "receipt": "r1"})], sent),
                 txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, get_receipt=polls)
    assert out == "async-pending" and st["receipt"] == "r1" and st["pending"] == sent[0]["nonce"]
    seen = []
    out2 = sp.run(_doc(), st, st["next_ts"], get=_get_async, post=None, txs_fn=lambda a: [],
                  sleep=lambda s: None, log=lambda m: None,
                  get_receipt=_poll([(200, {"status": "included", "txHash": "0x9"})], seen))
    assert out2.startswith("claimed-async:included") and len(seen) == 1 and len(sent) == 1   # không POST lại


def test_async_transfer_failed_moves_to_a_higher_nonce_in_a_minute():
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get_async, post=_post([(202, {"status": "pending", "receipt": "r"})], sent),
                 txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None,
                 get_receipt=_poll([(502, {"status": "transfer_failed"})], []))
    assert out == "refused:502:transfer_failed" and sent[0]["nonce"] in st["used"] and "receipt" not in st
    assert st["next_ts"] == now + sp.POLL_MIN_SEC + 60


def test_lost_receipt_resends_the_same_nonce():
    st = {"pending": "123", "receipt": "old"}
    doc = _doc()
    doc["claims"].append({"nonce": "123", "signature": "0x00", "not_before": DAY0})
    sent = []
    out = sp.run(doc, st, DAY0 + 20 * 3600, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None,
                 log=lambda m: None, get_receipt=_poll([(404, {})], []),
                 post=_post([(200, {"success": True, "txHash": "0x5"})], sent))
    assert out.startswith("claimed") and sent[0]["nonce"] == "123"


def test_long_retry_after_defers_to_the_next_scheduled_run():
    st = {}
    now = DAY0 + 20 * 3600

    def post(url, body):
        return 202, {"status": "pending", "receipt": "r"}, {"Retry-After": "600"}
    out = sp.run(_doc(), st, now, get=_get_async, post=post, txs_fn=lambda a: [], sleep=lambda s: 1 / 0,
                 log=lambda m: None, get_receipt=None)
    assert out == "async-pending" and st["next_ts"] == now + 600 and st["receipt"] == "r"


def test_busy_cadence_30_sends_20_seconds_apart():
    # chủ ví 25/12 22h25: máy nhà 30 lần (làn Actions cũng 30 từ 26/12) cách nhau 20 giây, mỗi 20 phút một đợt; đợt phải xong trước giờ đợt kế
    assert (sp.TRIES, fac.BUSY_TRIES_MAX, sp.PAUSE_SEC, sp.BUSY_WAIT) == (30, 30, 20, 1200)
    assert (sp.TRIES - 1) * sp.PAUSE_SEC < sp.BUSY_WAIT


# --- Khung giờ máy nhà (13/12) + 409 nonce_reused (làn Actions đã dùng nonce cao hơn) ---

HOME_W = fac.claim_window("4-14")                             # khung mẫu cho các test cơ chế chia khung


def test_home_window_matches_task_schedule_and_presigned_slots():
    w = fac.claim_window("1-11")                               # khung cũ của máy nhà (đặt lại bằng biến trên máy); làn Actions 11-1
    assert w == (60, 660) and sp.HOME_WINDOW == "1-11"         # 28/12: về lại khung của máy nhà
    gh = fac.claim_window("11-1")                              # hai làn không bao giờ cùng được gửi
    assert not any(fac.in_window(DAY0 + s, w) and fac.in_window(DAY0 + s, gh) for s in range(1200))
    for h in range(24):                                        # chữ ký HH:05Z và lượt :01:29 / :21:29 / :41:29
        assert fac.in_window(DAY0 + h * 3600 + 5 * 60, w)
        assert fac.in_window(DAY0 + h * 3600 + 60 + 29, w)
    # bắt đầu :01:29, 20 giây một lần: 27 lần nằm trong khung; :06:29 (lượt đầu bị lỡ) còn 12 lần
    assert [fac.in_window(DAY0 + 60 + 29 + k * sp.PAUSE_SEC, w) for k in range(sp.TRIES)] == [True] * 27 + [False] * 3   # khung dừng đợt
    assert sum(fac.in_window(DAY0 + 6 * 60 + 29 + k * sp.PAUSE_SEC, w) for k in range(sp.TRIES)) == 12


def test_home_outside_window_sends_nothing():
    sent, st = [], {}
    now = DAY0 + 20 * 3600 + 16 * 60                           # phút 16 của chu kỳ: khung làn Actions
    out = sp.run(_doc(), st, now, get=_get, post=_post([], sent), txs_fn=lambda a: [], window=HOME_W)
    assert out == "window-wait" and sent == [] and "pending" not in st
    assert st["next_ts"] == DAY0 + 20 * 3600 + 20 * 60 + 240


def test_home_burst_stops_at_window_end_then_next_window():
    sent, naps, st = [], [], {}
    now = DAY0 + 20 * 3600 + 12 * 60                           # phút 12: còn 2 phút khung
    out = sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "faucet_busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None, window=HOME_W)
    n = next(k for k in range(sp.TRIES) if not fac.in_window(now + k * sp.PAUSE_SEC, HOME_W))   # lần đầu ra khỏi khung
    assert 1 < n < sp.TRIES
    assert out == "busy-retry-later" and len(sent) == n and st["pending"] == sent[0]["nonce"]
    assert st["next_ts"] == DAY0 + 20 * 3600 + 20 * 60 + 240


def test_home_burst_takes_the_slot_about_to_open_but_keeps_a_nonce_that_may_have_reached_the_faucet():
    w, edge = fac.claim_window("4-14"), (503, {"reason": "faucet_busy", "queue": "busy"})
    slot = DAY0 + 20 * 3600 + 5 * 60
    old = str((DAY0 + 19 * 3600 + 5 * 60) * 1000)
    ok = (200, {"success": True, "txHash": "0x1"})
    for reached, want in ((False, str(slot * 1000)), (True, old)):   # chỉ bị đầy ở cổng -> mới; từng hết giờ chờ -> giữ
        sent, st = [], {"pending": old, "busy_nonce": old, **({"maybe_in": old} if reached else {})}
        out = sp.run(_doc(), st, slot - 30, get=_get, post=_post([ok], sent), txs_fn=lambda a: [], window=w)
        assert out.startswith("claimed") and sent[0]["nonce"] == want
    # hết giờ chờ trong đợt rồi mới báo đầy: được đánh dấu để đợt sau giữ nguyên
    sent, st, n = [], {}, [0]

    def post(url, body):
        sent.append(body)
        n[0] += 1
        if n[0] == 1:
            raise TimeoutError("x")
        return edge[0], edge[1], {}
    sp.run(_doc(), st, slot + 5, get=_get, post=post, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, window=w)
    assert st["pending"] == st["busy_nonce"] == st["maybe_in"] == sent[0]["nonce"]


def test_home_nonce_reused_moves_to_next_signature_above_floor_not_6h():
    st = {"pending": str((DAY0 + 19 * 3600 + 5 * 60) * 1000)}
    now = DAY0 + 20 * 3600 + 6 * 60
    floor = (DAY0 + 20 * 3600 + 30 * 60) * 1000                # làn Actions đã dùng nonce 20:30Z
    sent = []
    r409 = (409, {"reason": "nonce_reused", "error": f"Nonce already used; sign a nonce greater than {floor}"})
    out = sp.run(_doc(), st, now, get=_get, post=_post([r409], sent), txs_fn=lambda a: [], window=HOME_W)
    assert out == "nonce-reused-next-signature" and "pending" not in st and st["nonce_floor"] == str(floor)
    assert st["next_ts"] == DAY0 + 21 * 3600 + 5 * 60          # chữ ký kế tiếp cao hơn mốc: 21:05Z (không phải 6 giờ)
    # tới giờ: gửi đúng chữ ký 21:05Z
    sent2 = []
    ok = (200, {"success": True, "txHash": "0xabc"})
    out2 = sp.run(_doc(), st, DAY0 + 21 * 3600 + 5 * 60 + 29, get=_get, post=_post([ok], sent2),
                  txs_fn=lambda a: [], window=HOME_W)
    assert out2.startswith("claimed") and sent2[0]["nonce"] == str((DAY0 + 21 * 3600 + 5 * 60) * 1000)


# --- 502 khi hỏi biên nhận: hỏng thật hay chưa rõ (23/12) ---

def _resume(st, now, answer, sent=None, post=(), logs=None):
    return sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None,
                  log=(logs if logs is not None else []).append, get_receipt=_poll([answer], []),
                  post=_post(list(post), [] if sent is None else sent))


def test_home_502_without_a_reason_keeps_the_receipt_then_resends_the_same_nonce_when_none_is_newer():
    now, sent, logs = DAY0 + 20 * 3600, [], []
    nonce = sp.pick(_doc(), {}, now + fac.UNCLEAR_MAX)["nonce"]  # chữ ký mới nhất đã tới giờ: không có cái nào mới hơn
    for data in (None, {}, {"error": "Bad gateway"}):
        st = {"pending": nonce, "receipt": "rcpt-SECRET"}
        assert _resume(st, now, (502, data), logs=logs) == "async-poll-retry:502"
        assert st["receipt"] == "rcpt-SECRET" and st["pending"] == nonce and nonce not in st.get("used", [])
        assert st["next_ts"] == now + sp.POLL_ERROR_WAIT
    assert any("chưa rõ (502" in m for m in logs) and not any("SECRET" in m for m in logs)
    later = now + fac.UNCLEAR_MAX
    out = _resume(st, later, (502, None), sent=sent, post=[(200, {"success": True, "txHash": "0x5"})])
    assert out.startswith("claimed") and sent[0]["nonce"] == nonce and "unclear_ts" not in st


def _two():
    cs = sorted(_doc()["claims"], key=lambda c: c["not_before"])
    return cs[0]["nonce"], cs[1]["nonce"], cs[1]["not_before"] + 30


def _grant(ts, amount="10,000,000,000,000,000,000"):
    return {"hash": "0xg", "timestamp": ts * 1000, "success": True, "section": "balances", "method": "transferKeepAlive",
            "sender": "5Fau", "params": [{"Id": ADDR}, amount]}


def test_home_502_that_stays_switches_to_the_newer_signature():
    old, new, now = _two()
    st, sent, naps, logs = {"pending": old, "receipt": "rcpt-SECRET", "busy_nonce": old}, [], [], []
    out = sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [], sleep=naps.append, log=logs.append,
                 get_receipt=_poll([(502, None), (502, None)], []), post=_post([(200, {"success": True, "txHash": "0x5"})], sent))
    assert naps == [60] and out.startswith("claimed") and [x["nonce"] for x in sent] == [new]
    assert old in st["used"] and not {"receipt", "unclear_ts", "busy_nonce"} & set(st)
    assert any("chữ ký mới hơn" in m for m in logs) and not any("SECRET" in m for m in logs)


def test_home_only_a_lasting_502_drops_the_signature():
    old, _, now = _two()
    for code in (503, 504, 520, 429):
        st = {"pending": old, "receipt": "r", "unclear_ts": now - 600}
        assert _resume(st, now, (code, None)) == f"async-poll-retry:{code}"
        assert st["pending"] == old and st["receipt"] == "r" and old not in st.get("used", [])
    st, sent = {"pending": old, "receipt": "r"}, []                                 # 502 một lần rồi có kết quả: vẫn là chữ ký cũ
    out = sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, post=_post([], sent),
                 get_receipt=_poll([(502, None), (200, {"status": "finalized", "txHash": "0x7"})], []))
    assert out.startswith("claimed-async") and not sent and "unclear_ts" not in st


def test_home_502_then_a_late_grant_does_not_claim_again():
    old, _, now = _two()
    st, sent, reads = {"pending": old, "receipt": "r", "last_ok_ts": now - 7200}, [], []

    def txs(a):
        reads.append(a)
        return [] if len(reads) == 1 else [_grant(now - 20)]
    out = sp.run(_doc(), st, now, get=_get_async, txs_fn=txs, sleep=lambda s: None, log=lambda m: None, spend_fn=lambda a, t: 1.0,
                 get_receipt=_poll([(502, None), (502, None)], []), post=_post([], sent))
    assert out == "claimed-late" and not sent and st["last_ok_ts"] == now - 20 and st["next_ts"] == now + sp.REFILL_RETRY


def test_home_502_with_only_the_old_grant_claims_again():
    old, new, now = _two()
    st, sent = {"pending": old, "receipt": "r", "last_ok_ts": now - 7200}, []       # khoản cũ vẫn nằm trong lịch sử ví
    out = sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [_grant(now - 7200)], sleep=lambda s: None, log=lambda m: None,
                 spend_fn=lambda a, t: 1.0, get_receipt=_poll([(502, None), (502, None)], []),
                 post=_post([(200, {"success": True, "txHash": "0x5"})], sent))
    assert out.startswith("claimed:") and [x["nonce"] for x in sent] == [new]


def test_home_watch_claims_again_within_minutes_of_a_502():
    w = _World([(0, 10 ** 9)], answer=(202, {"status": "pending", "receipt": "r"}), headers={"Retry-After": "24"})
    w.t = float(W0 + 600)
    old = _doc()["claims"][0]["nonce"]
    w.st.update(pending=old)
    polls = iter([(202, {"status": "pending"})] * 3 + [(502, None)] * 2 + [(200, {"status": "finalized", "txHash": "0x9"})])
    out = sp.run(_doc(), w.st, w.t, get=lambda u: (200, _get_async(u)[1]) if u.endswith("/chain") else w.get(u), post=w.post,
                 txs_fn=lambda a: [], sleep=w.sleep, log=w.logs.append, clock=lambda: w.t, watch=True,
                 save=lambda: w.saves.append(dict(w.st)), get_receipt=lambda u, r: (*next(polls), {"Retry-After": "24"}))
    assert out.startswith("claimed-async:finalized") and len(w.sent) == 2
    (a, n1, _), (b, n2, _) = w.sent
    assert n1 == old and int(n2) > int(n1) and b - a <= 200                         # trước: bỏ lượt, ~8 phút sau mới xin lại
    assert any(s.get("receipt") is None and old in (s.get("used") or []) for s in w.saves)


def test_home_transfer_failed_in_reason_is_final_and_logged():
    now, logs = DAY0 + 20 * 3600, []
    st = {"pending": "123", "receipt": "r", "unclear_ts": now - 60}
    out = _resume(st, now, (502, {"status": "failed", "reason": "transfer_failed"}), logs=logs)
    assert out == "refused:502:transfer_failed"
    assert "123" in st["used"] and not {"receipt", "pending", "unclear_ts"} & set(st) and st["next_ts"] == now + 60
    assert any("transfer_failed" in m for m in logs)


def test_home_post_answered_502_transfer_failed_is_not_resent_in_the_burst():
    sent, st, now = [], {}, DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, txs_fn=lambda a: [], sleep=lambda s: 1 / 0,
                 post=_post([(502, {"reason": "transfer_failed"})], sent))
    assert out == "refused:502:transfer_failed" and len(sent) == 1 and sent[0]["nonce"] in st["used"]
    assert st["next_ts"] == now + 60


# --- 20 giây một lần; faucet hẹn trên 60 giây thì chờ đủ (25/12 tối) ---

def test_home_burst_waits_what_the_faucet_asks():
    now, sent, naps, logs, st = DAY0 + 20 * 3600, [], [], [], {}
    ans = [(503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": w}) for w in (31, 28, 1)]
    ans += [(503, {"reason": "faucet_busy"}), (200, {"success": True, "txHash": "0x1"})]
    out = sp.run(_doc(), st, now, get=_get, post=_post(ans, sent), txs_fn=lambda a: [], sleep=naps.append, log=logs.append)
    assert out.startswith("claimed") and naps == [20, 20, 20, sp.PAUSE_SEC] and len({b["nonce"] for b in sent}) == 1
    assert "chờ 20s (faucet hẹn 31s)" in logs[0] and "không hẹn" in logs[3]


def test_home_burst_fits_the_window_and_a_long_wait_is_not_cut_short():
    ans = (503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": 31})
    now, sent, st = DAY0 + 20 * 3600 + 4 * 60 + 44, [], {}
    sp.run(_doc(), st, now, get=_get, post=_post([ans] * sp.TRIES, sent), txs_fn=lambda a: [], sleep=lambda s: None,
           log=lambda m: None, window=HOME_W)
    assert len(sent) == 27 < sp.TRIES and st["next_ts"] == DAY0 + 20 * 3600 + 24 * 60          # khung hết trước 30 lần
    for w in (HOME_W, None):
        sent, naps, st = [], [], {}
        out = sp.run(_doc(), st, now, get=_get, txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None, window=w,
                     post=_post([(503, {"reason": "faucet_busy", "retryAfterSeconds": 3000})], sent))
        assert out == "busy-retry-later" and naps == [] and len(sent) == 1 and st["next_ts"] == now + 3000


# --- Canh lúc faucet mở rồi mới gửi (23/12) ---

def _get_queue(states):
    """/limits với hàng đợi đóng / mở lần lượt theo `states` (phần tử cuối lặp lại)."""
    seq = list(states)

    def g(url):
        if url.endswith("/chain"):
            return _get(url)
        ok = seq.pop(0) if len(seq) > 1 else seq[0]
        agent = dict(LIMITS["faucet"]["agent"], queue={"accepting": ok})
        return 200, {"faucet": {"status": "open", "agent": agent}, "claimService": {"indexerReady": True}, "signingHeld": False}
    return g


def test_home_waits_for_the_queue_to_open_and_does_not_count_the_checks():
    now, sent, naps, logs, st = DAY0 + 20 * 3600 + 4 * 60 + 30, [], [], [], {}
    out = sp.run(_doc(), st, now, get=_get_queue([True, False, False, True, False, True]), txs_fn=lambda a: [],
                 sleep=naps.append, log=logs.append, window=HOME_W,
                 post=_post([(503, {"reason": "faucet_busy", "queue": "busy"}), (200, {"success": True, "txHash": "0x1"})], sent))
    assert out.startswith("claimed") and len(sent) == 2 and naps == [sp.WATCH_POLL_SEC] * 2 + [sp.PAUSE_SEC, sp.WATCH_POLL_SEC]
    assert any("[1/30]" in m for m in logs) and sum("mở lại" in m for m in logs) == 2


def test_home_closed_all_window_sends_nothing_and_frees_the_signature():
    now = DAY0 + 20 * 3600 + 4 * 60 + 30
    nonce = _doc()["claims"][0]["nonce"]
    for st in ({}, {"pending": nonce}):
        had, sent, naps = st.get("pending"), [], []
        out = sp.run(_doc(), st, now, get=_get_queue([False]), post=_post([], sent), txs_fn=lambda a: [], sleep=naps.append,
                     log=lambda m: None, window=HOME_W)
        assert out == "queue-closed" and sent == [] and st.get("pending") == had
        assert st["next_ts"] == DAY0 + 20 * 3600 + 24 * 60 and fac.in_window(now + sum(naps), HOME_W)


def test_home_burst_uses_the_real_clock_for_the_window():
    now, t, sent = DAY0 + 20 * 3600 + 4 * 60 + 30, [0.0], []
    t[0] = now

    def slow(sec):
        t[0] += sec + 20                                           # mạng chậm: mỗi vòng tốn thêm 20 giây
    out = sp.run(_doc(), {}, now, get=_get, post=_post([(503, {"reason": "faucet_busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=slow, log=lambda m: None, window=HOME_W, clock=lambda: t[0])
    assert out == "busy-retry-later" and len(sent) < sp.TRIES and fac.in_window(t[0], HOME_W)


# --- Máy nhà canh liên tục (25/12) ---

SHUT = {"faucet": {"status": "open", "agent": {"claimPath": "/v1/testnet/agent-claims", "queue": {"accepting": False}}}}
W0 = DAY0 + 20 * 3600 + 11 * 60 + 29                          # phút 11:29 = ngoài khung 1-11 cũ


class _World:
    """Faucet mở trong các khoảng [a, b) giây tính từ W0; đồng hồ thật chạy theo sleep."""

    def __init__(self, opens, answer=(503, {"reason": "faucet_busy", "queue": "busy"}), headers=None, state=None):
        self.t, self.opens, self.answer, self.headers = float(W0), opens, answer, headers or {}
        self.st, self.sent, self.polls, self.saves, self.logs = state if state is not None else {}, [], 0, [], []

    def is_open(self):
        return any(a <= self.t - W0 < b for a, b in self.opens)

    def get(self, url):
        if url.endswith("/chain"):
            return 200, {"network": "testnet", "genesisHash": GEN}
        self.polls += 1
        return 200, LIMITS if self.is_open() else SHUT

    def post(self, url, body):
        self.sent.append((self.t - W0, body["nonce"], self.is_open()))
        return (*self.answer, self.headers)

    def sleep(self, s):
        self.t += s

    def run(self):
        return sp.run(_doc(), self.st, self.t, get=self.get, post=self.post, txs_fn=lambda a: [], sleep=self.sleep, log=self.logs.append,
                      clock=lambda: self.t, watch=True, save=lambda: self.saves.append(json.loads(json.dumps(self.st))))

    def day(self, seconds):
        """Tác vụ Windows: 5 phút một lần, bỏ qua lần nào lượt cũ còn chạy."""
        tick = W0
        while tick < W0 + seconds:
            if self.t <= tick:
                self.t = float(tick)
                self.run()
            tick += 300


def test_home_watches_outside_the_old_window_and_sends_when_it_opens():
    w = _World([(400, 460)], answer=(200, {"success": True, "txHash": "0xabc"}))
    assert w.run().startswith("claimed") and len(w.sent) == 1
    at, _, was_open = w.sent[0]
    assert was_open and 400 + fac.OPEN_SETTLE_SEC <= at < 400 + fac.OPEN_SETTLE_SEC + sp.WATCH_POLL_SEC


def test_home_watch_ends_before_the_task_runs_again_and_frees_an_unsent_signature():
    w = _World([])
    assert w.run() == "queue-closed" and w.sent == [] and "pending" not in w.st
    assert 1200 - 75 < w.t - W0 < 1200 and w.st["next_ts"] <= W0 + 1200      # lượt đúng 20 phút sau chạy ngay
    assert w.polls <= 1200 // sp.WATCH_POLL_SEC + 2


def test_home_watch_misses_no_opening_longer_than_a_minute():
    opens = [(k * 1130, k * 1130 + 75) for k in range(1, 30)]                 # rơi vào mọi chỗ của chu kỳ, kể cả lúc giao lượt
    w = _World(opens)
    w.day(9.5 * 3600)
    hit = {int(at // 1130) for at, _, _ in w.sent}
    assert hit == set(range(1, 30)) and all(o for _, _, o in w.sent)


def test_home_watch_keeps_sending_for_as_long_as_the_faucet_stays_open():
    w = _World([(0, 10 ** 9)], headers={"Retry-After": "27"})
    w.day(6 * 3600)
    ts = [a for a, _, _ in w.sent]
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    assert min(gaps) == 27 and max(gaps) <= 27 + 75                           # đúng 27 giây faucet hẹn; hở nhất là lúc giao lượt
    assert len(ts) >= 6 * 3600 / 27 * 0.93
    assert len(w.st["sent"]) <= 3600 / 27 + 1                       # file trạng thái không phình


def test_home_watch_waits_as_long_as_the_faucet_asks_even_across_runs():
    w = _World([(0, 10 ** 9)], headers={"Retry-After": "900"})
    w.day(3 * 3600)
    ts = [a for a, _, _ in w.sent]
    assert len(ts) >= 8 and min(b - a for a, b in zip(ts, ts[1:])) >= 900


def test_home_watch_sends_only_while_the_faucet_is_open():
    w = _World([(100, 220), (700, 790)], headers={"Retry-After": "27"})
    w.run()
    first, second = [a for a, _, _ in w.sent if a < 400], [a for a, _, _ in w.sent if a > 400]
    assert all(o for _, _, o in w.sent) and len(first) >= 2 and len(second) >= 2
    assert {b - a for x in (first, second) for a, b in zip(x, x[1:])} == {27.0}
    assert len({n for _, n, _ in w.sent}) == 1                                # cùng một chữ ký


def test_home_watch_waits_exactly_what_each_busy_answer_asks():
    busy = {"reason": "faucet_busy", "queue": "busy"}
    # như claimPace của kriptolia/flop-agent: đầy ở cổng = đúng giờ hẹn, ít nhất 10 giây; trả lời khác = ít nhất 60 giây
    for ans, hint, gap in [((503, busy), "22", 22), ((503, busy), "36", 36), ((503, busy), "90", 90), ((503, busy), "1", 10), ((503, busy), None, 60),
                           ((503, {"reason": "faucet_busy"}), "22", 60), ((503, {"reason": "signing_held"}), "90", 90),
                           ((503, {"reason": "indexer_unavailable"}), "27", 60), ((502, None), None, 60)]:
        w = _World([(0, 10 ** 9)], answer=ans, headers={"Retry-After": hint} if hint else {})
        w.run()
        ts = [a for a, _, _ in w.sent]
        assert len(ts) >= 1100 // gap and {b - a for a, b in zip(ts, ts[1:])} == {float(gap)}, (ans, hint)


def test_home_watch_rests_as_long_as_cloudflare_asks_and_logs_the_rate():
    w = _World([(0, 10 ** 9)], headers={"Retry-After": "27"})
    w.run()
    n = len(w.sent)
    w.answer, w.headers = (429, None), {"Retry-After": "3600"}
    w.t = float(W0 + 1200)
    assert w.run() == "edge-rate-limited:429" and len(w.sent) == n + 1
    at = w.sent[-1][0]
    assert any(f"{n + 1} lần trong 1 giờ" in m for m in w.logs)
    w.answer, w.headers = (503, {"reason": "faucet_busy", "queue": "busy"}), {"Retry-After": "27"}
    for k in range(5, 30):
        w.t = max(w.t, float(W0 + 300 * k))
        w.run()
    assert w.sent[n + 1][0] >= at + 3600 and w.sent[n + 1][1] == w.sent[0][1]  # nghỉ đủ 1 giờ, vẫn chữ ký cũ


def test_home_watch_saves_before_sending_and_keeps_the_receipt():
    w = _World([(0, 99)], answer=(202, {"status": "pending", "receipt": "0x" + "ab" * 16}), headers={"Retry-After": "999"})
    assert w.run() == "async-pending"
    assert w.saves[0]["pending"] == w.sent[0][1] and len(w.saves[0]["sent"]) == 1 and "receipt" not in w.saves[0]
    assert w.saves[1]["receipt"] == "0x" + "ab" * 16
    assert not any("ab" * 16 in m for m in w.logs)


def test_home_watch_ignores_a_broken_clock_in_the_saved_state():
    w = _World([(0, 99)], answer=(200, {"success": True, "txHash": "0x1"}),
               state={"sent": [W0 + 9e6] * 10 + ["x"], "hold_until": W0 + 9e6})
    assert w.run().startswith("claimed") and w.sent[0][0] < 5


def test_home_main_sends_sync_in_its_window_by_default_and_the_env_can_bring_the_watch_back(monkeypatch, tmp_path):
    f, seen = tmp_path / "p.json", []
    f.write_text(json.dumps(_doc()), encoding="utf-8")
    monkeypatch.setattr(sp, "run", lambda doc, st, now, **kw: seen.append((kw["watch"], kw["window"], kw["sync"], kw["keep"])) or "x")
    monkeypatch.delenv("FLOP_FAUCET_SYNC", raising=False)
    monkeypatch.delenv("FLOP_FAUCET_KEEP_CLAIM", raising=False)
    monkeypatch.delenv("FLOP_FAUCET_CLAIM_WINDOW", raising=False)
    sp.main(["--file", str(f)])
    monkeypatch.setenv("FLOP_FAUCET_CLAIM_WINDOW", "all")
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "off")
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    sp.main(["--file", str(f)])
    assert seen == [(False, (60, 660), True, False), (True, None, False, True)]


# --- máy nhà gửi đồng bộ (26/12) -----------------------------------------------------------------------------------
def _timeout_then(answers, sent):
    """Lần gửi có câu trả lời là Exception thì ném ra (faucet giữ kết nối tới hết giờ chờ)."""
    def post(url, body):
        sent.append(dict(body))
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a[0], a[1], {}
    return post


def test_home_sync_sends_without_async_and_takes_the_direct_answer():
    sent, st = [], {}
    post = _post([(503, {"reason": "faucet_busy", "queue": "busy"}), (200, {"success": True, "txHash": "0x7"})], sent)
    out = sp.run(_doc(), st, DAY0 + 20 * 3600, get=_get_async, post=post, txs_fn=lambda a: [], sleep=lambda s: None, sync=True)
    assert out.startswith("claimed:") and len(sent) == 2 and all("async" not in b for b in sent)
    assert sent[0]["nonce"] == sent[1]["nonce"] and "pending" not in st


def test_home_sync_stops_when_the_money_arrives_after_a_held_connection(monkeypatch):
    now, sent, st = DAY0 + 20 * 3600, [], {}
    monkeypatch.setattr(sp.fac, "incoming_grants", lambda txs, a: txs)
    arrived = lambda a: [{"ts": now + 90, "amount": 10.0}] if sent else []          # noqa: E731
    out = sp.run(_doc(), st, now, get=_get_async, post=_timeout_then([type("ReadTimeout", (Exception,), {})()], sent), txs_fn=arrived,
                 sleep=lambda s: None, sync=True, clock=lambda: now + 100)
    assert out == "claimed-late" and len(sent) == 1 and st["last_ok_ts"] == now + 90
    assert "pending" not in st and sent[0]["nonce"] in st["used"]


def test_home_sync_retries_the_same_nonce_when_a_held_connection_paid_nothing():
    sent, st = [], {}
    out = sp.run(_doc(), st, DAY0 + 20 * 3600, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None, sync=True,
                 post=_timeout_then([type("ReadTimeout", (Exception,), {})(), (200, {"success": True, "txHash": "0x8"})], sent))
    assert out.startswith("claimed:") and len(sent) == 2 and sent[0]["nonce"] == sent[1]["nonce"]


def test_home_sync_502_changes_signature_only_when_the_wallet_is_readable_and_unpaid():
    now, st, s1 = DAY0 + 20 * 3600, {}, []
    out = sp.run(_doc(), st, now, get=_get_async, post=_post([(502, None)], s1), txs_fn=lambda a: [], sleep=lambda s: None, sync=True)
    old = s1[0]["nonce"]
    assert out == "sync-502" and st["pending"] == old and st["next_ts"] == now + sp.RENEW_AFTER
    doc, later = _doc(), now + 300                                      # 20:05Z: chữ ký giờ kế vừa tới giờ
    ok = (200, {"success": True, "txHash": "0x9"})
    blind, s2 = json.loads(json.dumps(st)), []                                      # không đọc được ví: giữ chữ ký cũ
    sp.run(doc, blind, later, get=_get_async, post=_post([ok], s2), txs_fn=lambda a: None, sleep=lambda s: None, sync=True)
    assert s2[0]["nonce"] == old
    s3 = []
    sp.run(doc, st, later, get=_get_async, post=_post([ok], s3), txs_fn=lambda a: [], sleep=lambda s: None, sync=True)
    assert int(s3[0]["nonce"]) > int(old) and old in st["used"] and "sync_502" not in st


def test_home_sync_timeout_then_edge_busy_moves_on_next_burst_when_the_wallet_is_unpaid():
    now, st, s1 = DAY0 + 20 * 3600 + 5 * 60, {}, []
    edge = (503, {"reason": "faucet_busy", "queue": "busy"})
    sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, sync=True,
           post=_timeout_then([type("ReadTimeout", (Exception,), {})()] + [edge] * sp.TRIES, s1))
    old = s1[0]["nonce"]
    assert st["pending"] == old and {b["nonce"] for b in s1} == {old}
    ok = (200, {"success": True, "txHash": "0x9"})
    for txs in (lambda a: [], lambda a: None):          # 29/12: explorer hỏng, giữ chữ ký cũ mãi -> 409 lúc lọt cửa
        s2, st2 = [], {**json.loads(json.dumps(st)), "next_ts": 0}
        sp.run(_doc(), st2, now + 3600, get=_get_async, post=_post([ok], s2), txs_fn=txs, sleep=lambda s: None, sync=True)
        assert int(s2[0]["nonce"]) > int(old) and old in st2["used"]


def test_home_moves_to_the_next_signature_at_the_next_burst_even_when_the_wallet_cannot_be_read():
    """29/12: đơn 00:24 bị giữ 00:28, làn kia đã gửi 00:31; đợt 00:41 phải dùng chữ ký 00:44 chứ không gửi lại 00:24."""
    doc = _doc5()
    burst = next(int(c["not_before"]) for c in doc["claims"] if int(c["not_before"]) >= G0) - 180                                      # đợt mở ở phút 1, khung chữ ký ở phút 4
    st, s1, s2, t = {}, [], [], [0]
    edge = (503, {"reason": "faucet_busy", "queue": "busy"})

    def go(at, answers, sent):
        t[0] = 0
        return sp.run(doc, st, at, get=_get_async, txs_fn=lambda a: None, spend_fn=lambda a, x: None, log=lambda m: None, sync=True,
                      sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: at + t[0], window=fac.claim_window("1-11"), post=_timeout_then(answers, sent))
    go(burst, [edge] * 20 + [type("ReadTimeout", (Exception,), {})()] + [edge] * 40, s1)
    st["next_ts"] = 0
    go(burst + 1200, [(200, {"success": True, "txHash": "0x9"})], s2)
    assert len(s1) > 21 and int(s2[0]["nonce"]) > int(s1[-1]["nonce"])


def test_home_sync_is_on_unless_switched_off_and_waits_long_enough(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_SYNC", raising=False)
    assert sp.home_sync() is True
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "off")
    assert sp.home_sync() is False
    seen = {}

    class R:
        status_code, content, headers = 200, b"{}", {}

        def json(self):
            return {}
    monkeypatch.setattr(sp.requests, "post", lambda url, **k: seen.update(k) or R())
    sp.http_post_sync("https://x", {"a": 1})
    assert seen["timeout"] == sp.fac.SYNC_POST_TIMEOUT == 100


# --- giữ đơn qua 502, theo cách của kriptolia/flop-agent (27/12) ------------------------------------------------------
EDGE = (503, {"reason": "faucet_busy", "queue": "busy"})
TAKEN = (202, {"status": "pending", "receipt": "rcpt-SECRET"})


class _Keep(_World):
    """`posts(giây, lần)` / `asks(giây, lần)` = câu trả lời; `money` = giây tiền về ví (None = chưa)."""

    def __init__(self, posts, asks, money=None, state=None):
        super().__init__([(0, 10 ** 9)], state=state)
        self.posts, self.asks_fn, self.money, self.asked = posts, asks, money, []

    def post(self, url, body):
        assert body["async"] is True
        self.sent.append((self.t - W0, body["nonce"], True))
        return (*self.posts(self.t - W0, len(self.sent)), {"Retry-After": "28"})

    def ask(self, url, receipt):
        assert receipt == "rcpt-SECRET"
        self.asked.append(self.t - W0)
        return (*self.asks_fn(self.t - W0, len(self.asked)), {"Retry-After": "28"})

    def run(self):
        def txs(addr):
            return [_grant(int(W0 + self.money))] if self.money is not None and self.t >= W0 + self.money else []
        return sp.run(_doc(), self.st, self.t, get=lambda u: (200, _get_async(u)[1]) if u.endswith("/chain") else self.get(u),
                      post=self.post, txs_fn=txs,
                      sleep=self.sleep, log=self.logs.append, clock=lambda: self.t, watch=True, keep=True, get_receipt=self.ask,
                      spend_fn=lambda a, t: 1.0, save=lambda: self.saves.append(json.loads(json.dumps(self.st))))


def test_home_keeps_the_same_claim_through_502_until_it_is_paid():
    # nhận đơn ngay, rồi 502 gần 25 phút; đến lần gửi thứ 50 faucet nhận lại đúng đơn đó và trả.
    w = _Keep(lambda t, n: TAKEN if n in (1, 50) else EDGE,
              lambda t, n: (200, {"status": "finalized", "txHash": "0x9"}) if len(w.sent) >= 50 else (502, None))
    outs = []
    while not outs or not outs[-1].startswith("claimed"):
        outs.append(w.run())
        assert len(outs) < 5
        w.t = max(w.t, float(w.st.get("next_ts") or 0))
    assert len(outs) == 2 and outs[-1].startswith("claimed-async:finalized")                       # 28 giây một lần: qua hai lượt lịch
    assert len({n for _, n, _ in w.sent}) == 1 and len(w.sent) == 50
    assert "receipt" not in w.st and "bare502" not in w.st and "pending" not in w.st
    assert not any("SECRET" in m for m in w.logs)
    gaps = [b[0] - a[0] for a, b in zip(w.sent[1:], w.sent[2:])]
    assert min(gaps) >= 28                                                                         # không gửi sớm hơn giờ faucet hẹn
    assert sum(b - a < sp.RECEIPT_EVERY for a, b in zip(w.asked, w.asked[1:])) <= len(outs) - 1    # chỉ lúc sang lượt mới


def test_home_drops_the_claim_only_after_four_hours_of_502():
    w = _Keep(lambda t, n: TAKEN if n == 1 else EDGE, lambda t, n: (502, None))
    while w.t < W0 + 7 * 3600:
        w.run()
        w.t = max(w.t + 1, float(w.st.get("next_ts") or 0))
    first = w.sent[0][1]
    same = [t for t, n, _ in w.sent if n == first]
    newer = [t for t, n, _ in w.sent if n != first]
    assert newer and all(int(n) > int(first) for _, n, _ in w.sent if n != first)
    assert fac.HOLD_502_SEC - 60 <= max(same) <= fac.HOLD_502_SEC + 120 and max(same) < newer[0]
    assert first in w.st["used"] and any("bỏ đơn cũ" in m for m in w.logs)


def test_home_pending_answers_restart_the_502_clock():
    st = {"bare502": [W0 - fac.HOLD_502_SEC - 60, 50]}
    assert sp.follow_receipt({**st, "receipt": "r", "pending": "1"}, W0, "u", get_receipt=lambda u, r: (502, None, {}),
                             sleep=lambda s: None, log=lambda m: None, keep=True) is None
    s2, ans = {**st, "receipt": "r", "pending": "1"}, iter([(202, {"status": "pending"}, {}), (502, None, {})])
    assert sp.follow_receipt(s2, W0, "u", get_receipt=lambda u, r: next(ans), sleep=lambda s: None, log=lambda m: None, keep=True) == sp.RESEND
    assert s2["receipt"] == "r" and s2["bare502"][1] == 1


def test_home_holding_a_claim_stops_when_the_money_is_in_the_wallet():
    w = _Keep(lambda t, n: TAKEN if n == 1 else EDGE, lambda t, n: (502, None), money=300)
    assert w.run() == "claimed-late"
    assert w.t - W0 < 420 and "receipt" not in w.st and "pending" not in w.st and w.sent[0][1] in w.st["used"]


def test_home_holding_a_claim_other_answers():
    # 5xx / mất mạng khi hỏi biên nhận, "faucet_busy" không kèm queue: vẫn giữ đơn; 409 / từ chối: bỏ cả biên nhận.
    def boom(u, r):
        raise OSError("mạng")
    for g in (boom, lambda u, r: (503, {"queue": "busy"}, {}), lambda u, r: (500, None, {})):
        st = {"receipt": "r", "pending": "1"}
        assert sp.follow_receipt(st, W0, "u", get_receipt=g, sleep=lambda s: None, log=lambda m: None, keep=True) == sp.RESEND
        assert st == {"receipt": "r", "pending": "1"}
    w = _Keep(lambda t, n: TAKEN if n == 1 else (503, {"reason": "faucet_busy"}) if n < 6 else (409, {"reason": "nonce_reused"}),
              lambda t, n: (502, None))
    assert w.run() == "nonce-reused-next-signature"
    assert len(w.sent) == 6 and len({n for _, n, _ in w.sent}) == 1 and not {"receipt", "pending", "bare502"} & set(w.st)
    w = _Keep(lambda t, n: TAKEN if n == 1 else (429, {"reason": "ip_cooldown"}), lambda t, n: (502, None))
    assert w.run() == "rate-limited-keep-claim:429" and w.st["receipt"] and w.st["pending"] == w.sent[0][1]
    assert w.st["next_ts"] >= w.t + sp.EDGE_LIMIT_WAIT - 1


def test_home_gives_up_a_claim_that_stays_pending_for_too_long():
    w = _Keep(lambda t, n: TAKEN, lambda t, n: (202, {"status": "pending"}))
    while w.t < W0 + 20 * 3600:
        w.run()
        w.t = max(w.t + 1, float(w.st.get("next_ts") or 0))
    first = w.sent[0][1]
    last, newer = max(t for t, n, _ in w.sent if n == first), min(t for t, n, _ in w.sent if n != first)
    born = int(first) // 1000 - W0
    assert last <= born + fac.KEEP_NONCE_AGE + sp.WATCH_SEC and born + fac.KEEP_NONCE_AGE < newer + 1 and newer < born + fac.KEEP_NONCE_AGE + sp.WATCH_SEC + 900


# --- hai làn dùng chung một đơn (28/12) --------------------------------------------------------------------------------
G0 = DAY0 + 20 * 3600 + 240                                 # một khung :04 của bộ chữ ký thật (mỗi 5 phút)


def _doc5():
    return ps.build(KEY, ADDR, GEN, [G0 + k * 300 for k in range(-240, 240)])


def _busy_then(answers, sent):
    it = iter(answers)

    def post(url, body):
        sent.append(body["nonce"])
        st, d = next(it, EDGE)
        return st, d, {"Retry-After": "28"}
    return post


def _home(st, now, answers, sent, grant=None, **kw):
    t = [now]
    return sp.run(_doc5(), st, now, get=_get_async, post=_busy_then(answers, sent), txs_fn=lambda a: [_grant(grant)] if grant else [],
                  sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], log=lambda m: None, watch=True, keep=True,
                  get_receipt=lambda u, r: (502, None, {}), spend_fn=lambda a, x: 1.0, **kw)


def test_both_lanes_choose_the_same_claim(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    for grant in (None, G0 - 7000, G0 - 40000):
        home, gh = [], []
        _home({}, G0 + 100, [], home, grant=grant)
        fac.run_step({}, KEY, ADDR, G0 + 2500, _get_async, lambda u, b: gh.append(b["nonce"]) or (*EDGE, {}),
                     grants_fn=lambda a: [_grant(grant)] if grant else [], http_get_receipt=lambda u, r: (502, None, {}))
        assert len(set(home)) == 1 and set(gh) == set(home)


def test_github_joins_the_claim_the_home_lane_is_holding(monkeypatch):
    """30/12: máy nhà giữ đơn ở phút :09 (không thuộc khung 20 phút cũ); số mới hơn của làn GitHub sẽ làm hỏng đơn đó."""
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    held, gh = str((G0 + 300) * 1000), []
    r409 = (409, {"reason": "nonce_reused", "error": f"sign a nonce greater than {held}"}, {})

    def post(url, body):
        gh.append(body["nonce"])
        return (*EDGE, {}) if int(body["nonce"]) >= int(held) else r409
    rec = {}
    for k in range(4):
        rec, _, _ = fac.run_step({**rec, "next_ts": 0}, KEY, ADDR, G0 + 700 + k * 1200, _get_async, post,
                                 grants_fn=lambda a: [_grant(G0 - 7000)], http_get_receipt=lambda u, r: (502, None, {}))
    assert int(gh[0]) < int(held) and gh[1:] == [held] * 3 and rec["nonce"] == held


def test_an_old_nonce_that_just_got_in_is_still_held_for_four_hours(monkeypatch):
    """30/12: số cấp 15 giờ trước mới lọt cổng thì vẫn giữ theo mốc 502, không bị bỏ vì hạn tuổi KEEP_NONCE_AGE."""
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    old, edge = str((G0 - 15 * 3600) * 1000), []
    now = G0 + 3600 + 60                                                                 # số đã 16 giờ 1 phút tuổi
    st = {"pending": old, "receipt": "r", "maybe_in": old, "bare502": [now - 3600, 9]}
    _home(st, now, [], edge)
    assert set(edge) == {old} and st["receipt"] == "r"
    gh = []
    rec = {"nonce": old, "receipt": "r", "maybe_in": old, "last_nonce": old, "bare502": [now - 3600, 9]}
    fac.run_step(rec, KEY, ADDR, now, _get_async, lambda u, b: gh.append(b["nonce"]) or (*EDGE, {}), grants_fn=lambda a: [],
                 http_get_receipt=lambda u, r: (502, None, {}))
    assert gh == [old]


def test_a_claim_that_never_reached_the_faucet_is_realigned(monkeypatch):
    """Hai làn cầm hai số khác nhau mà chưa làn nào lọt cổng: cả hai về cùng một số ở lượt sau."""
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    grant, home, gh = G0 - 7000, [], []
    _home({"pending": str(G0 * 1000), "busy_nonce": str(G0 * 1000)}, G0 + 700, [], home, grant=grant)
    odd = str((G0 + 90) * 1000 + 123)                                                    # số ký kiểu cũ của làn GitHub
    fac.run_step({"nonce": odd, "last_nonce": odd}, KEY, ADDR, G0 + 700, _get_async, lambda u, b: gh.append(b["nonce"]) or (*EDGE, {}),
                 grants_fn=lambda a: [_grant(grant)], http_get_receipt=lambda u, r: (502, None, {}))
    assert set(home) == set(gh) == {fac.shared_nonce(G0 + 700, grant)}


def test_home_holds_its_claim_by_default_only_when_it_claims_async(monkeypatch):
    for sync, keep, want in (("off", "", True), ("off", "off", False), ("", "", False), ("on", "", False), ("on", "on", True)):
        monkeypatch.setenv("FLOP_FAUCET_SYNC", sync)
        monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", keep)
        assert sp.home_keep() is want, (sync, keep)


def test_home_takes_over_the_github_claim_on_409():
    theirs, sent = str(G0 * 1000), []
    mine = str((G0 - 1200) * 1000)
    r409 = (409, {"reason": "nonce_reused", "error": f"sign a nonce greater than {theirs}"})
    st = {"pending": mine, "receipt": "r"}
    assert _home(st, G0 + 100, [r409, TAKEN], sent) == "busy-retry-later"
    assert sent[0] == mine and set(sent[1:]) == {theirs} and st["pending"] == theirs and st["receipt"] == TAKEN[1]["receipt"]
    # số không thuộc bộ chữ ký (đơn kiểu cũ của GitHub): như trước, đợi chữ ký cao hơn
    st = {"pending": mine, "receipt": "r"}
    odd = (409, {"reason": "nonce_reused", "error": f"sign a nonce greater than {int(theirs) + 7}"})
    assert _home(st, G0 + 100, [odd], []) == "nonce-reused-next-signature" and "pending" not in st


def test_two_lanes_never_kill_each_others_claim_for_five_hours_of_502(monkeypatch):
    """Faucet giả: nhớ số cao nhất đã nhận, số thấp hơn -> 409; phần lớn lần gửi bị báo đầy; hỏi biên nhận luôn 502."""
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    top, n, codes, taken = [0], [0], [], set()

    def post(url, body):
        n[0] += 1
        if n[0] % 17:
            return (*EDGE, {"Retry-After": "28"})
        x = int(body["nonce"])
        codes.append(409 if x < top[0] else 202)
        if x < top[0]:
            return 409, {"reason": "nonce_reused", "error": f"sign a nonce greater than {top[0]}"}, {}
        top[0] = x
        taken.add(x)
        return 202, {"status": "pending", "receipt": "rcpt"}, {"Retry-After": "28"}

    home, gh, grant = {}, {"nonce": str((G0 - 9000) * 1000 + 7)}, G0 - 7000             # GitHub đang giữ một đơn kiểu cũ
    kw = dict(get=_get_async, post=post, log=lambda m: None, spend_fn=lambda a, x: 1.0, get_receipt=lambda u, r: (502, None, {}))
    for k in range(15):
        now = G0 + 60 + k * 1200
        t = [now]
        sp.run(_doc5(), home, now, txs_fn=lambda a: [_grant(grant)], sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0],
               watch=True, keep=True, **kw)
        gh, _, _ = fac.run_step({**gh, "next_ts": 0}, KEY, ADDR, now + 600, _get_async, post, grants_fn=lambda a: [_grant(grant)],
                                http_get_receipt=lambda u, r: (502, None, {}), sleep=lambda s: None, log=lambda m: None)
    assert codes.count(202) > 10 and codes.count(409) <= 1                               # chỉ đơn kiểu cũ bị từ chối
    assert len(taken) == 1 and gh["nonce"] == home["pending"] == str(top[0])


# --- 30/12: chữ ký 5 phút một cái, thay đơn bị giữ ngay trong đợt ----------------------------------------------------
def test_presign_every_5_minutes_keeps_the_old_20_minute_slots(tmp_path):
    s = ps.every_slots(5).split(",")
    assert len(s) == 288 and s[:3] == ["00:04", "00:09", "00:14"] and s[-1] == "23:59"
    assert {"00:04", "00:24", "00:44", "13:24"} <= set(s)
    for bad in (0, 7, 61):
        try:
            ps.every_slots(bad)
            assert False, bad
        except ValueError:
            pass
    out = tmp_path / "p.json"
    assert ps.main(["--expect", ADDR, "--days", "2", "--every", "5", "--out", str(out), "--start", "2026-11-29"],
                   prompt=lambda p: SEED, get=_get, now=DAY0) == 0
    c = json.loads(out.read_text(encoding="utf-8"))["claims"]
    assert len(c) == 576 and {b["not_before"] - a["not_before"] for a, b in zip(c, c[1:])} == {300}
    assert c[0]["not_before"] == DAY0 + 4 * 60
    assert ps.main(["--expect", ADDR, "--every", "7", "--out", str(out)], prompt=lambda p: SEED, get=_get, now=DAY0) == 1


class _Held(_World):
    """Máy nhà canh liên tục, gửi đồng bộ: lần gửi thứ `held` bị faucet giữ 100 giây rồi hết giờ chờ, còn lại báo bận."""

    def __init__(self, doc, txs=lambda t: [], held=1):
        super().__init__([(0, 10 ** 9)])
        self.doc, self.txs, self.held = doc, txs, held

    def post(self, url, body):
        self.sent.append((self.t - W0, body["nonce"], True))
        if len(self.sent) == self.held:
            self.t += 100
            raise type("ReadTimeout", (Exception,), {})()
        return 503, {"reason": "faucet_busy", "queue": "busy"}, {}

    def run(self):
        return sp.run(self.doc, self.st, self.t, get=self.get, post=self.post, txs_fn=lambda a: self.txs(self.t - W0),
                      spend_fn=lambda a, t: 1.0, sleep=self.sleep, log=self.logs.append, clock=lambda: self.t, watch=True,
                      sync=True, save=lambda: None)


def _every5():
    return ps.build(KEY, ADDR, GEN, ps.slot_times("2026-11-29", 2, ps.every_slots(5)))


def test_home_replaces_a_held_claim_five_minutes_later_in_the_same_watch():
    w = _Held(_every5())
    w.run()
    old = w.sent[0][1]
    new = [(a, n) for a, n, _ in w.sent if n != old]
    assert new and 100 + fac.TIMEOUT_RENEW <= new[0][0] <= 100 + fac.TIMEOUT_RENEW + 2 * sp.WATCH_MIN
    assert len({n for _, n in new}) == 1 and int(new[0][1]) > int(old) and old in w.st["used"]
    assert sum("dùng chữ ký mới hơn" in m for m in w.logs) == 1


def test_home_waits_ten_minutes_before_replacing_when_the_wallet_cannot_be_read():
    w = _Held(_every5(), txs=lambda t: None)
    w.run()
    old = w.sent[0][1]
    first_new = min(a for a, n, _ in w.sent if n != old)
    assert 100 + fac.TIMEOUT_RENEW + fac.UNREAD_EXTRA <= first_new <= 100 + fac.TIMEOUT_RENEW + fac.UNREAD_EXTRA + 2 * sp.WATCH_MIN


def test_home_keeps_a_held_claim_while_no_newer_signature_exists():
    w = _Held(_doc())                                   # chữ ký cũ: mỗi giờ một cái
    w.run()
    assert len({n for _, n, _ in w.sent}) == 1


def test_home_stops_when_the_held_claim_is_paid_meanwhile():
    w = _Held(_every5(), txs=lambda t: [_grant(int(W0 + 200))] if t >= 200 else [])
    assert w.run() == "claimed-late"
    assert len({n for _, n, _ in w.sent}) == 1 and "pending" not in w.st


# --- chạy xong hết phiên mới xin (31/12) ---------------------------------------------------------------------------------

def test_spend_hold_waits_while_the_wallet_can_still_spend_but_not_forever():
    st, H = {}, sp.SPEND_HOLD
    assert sp.spend_hold(st, 1000, 12.2, 0) == H                       # tiền vừa về
    L = sp.fac.SESSION_HOLD
    assert sp.spend_hold(st, 1600, 1.0, 2) == L                        # vừa mở hai phiên: tính giờ từ lúc này
    assert sp.spend_hold(st, 1900, 1.0, 2) == L - 300
    assert sp.spend_hold(st, 1600 + H, 1.0, 1) == L - H                # phiên ~5 giờ của lượt còn đang chạy: chờ tiếp
    assert sp.spend_hold(st, 1600 + L, 1.0, 1) == 0                    # quá thời hạn một job GitHub: xin
    assert sp.spend_hold(st, 2000 + L, 1.0, 1) == 0
    assert sp.spend_hold(st, 3000 + L, 15.0, 1) == L                   # tiền mới về: tính lại
    assert sp.spend_hold(st, 4000 + L, 1.0, 0) == 0 and "spending" not in st


def test_a_long_session_is_paid_before_the_claim_goes_out():
    """30/12: phiên 120 lượt được trả sau tới ~125 phút; xin trước đó thì faucet chỉ trả mức sàn 10 FLOP."""
    st, m = {}, 60
    assert sp.spend_hold(st, 0, 12.2, 0) > 0
    for t in (10, 60, 121, 135):                                              # mở ở phút 10, còn chạy
        rows = [{"status": "open", "openedAt": 10 * m * 1000}]
        assert sp.spend_hold(st, t * m, 2.9, sp.fac.running_sessions(rows, t * m)) > 0, t
    assert sp.spend_hold(st, 136 * m, 2.9, 0) == 0                            # vừa được trả: xin ngay
    assert sp.fac.running_sessions(rows, 161 * m) == 0                        # kẹt cọc: thôi tính là đang chạy


def test_a_session_opened_late_still_finishes_before_the_claim():
    """Tiền về phút 0, tới phút 100 mới có miner: phiên chạy tới phút 210 vẫn phải được chờ (trước đây hết giờ ở phút 150)."""
    st, m = {}, 60
    for t in range(0, 100, 5):
        assert sp.spend_hold(st, t * m, 12.2, 0) > 0
    for t in range(100, 211, 5):
        assert sp.spend_hold(st, t * m, 1.5, 1) > 0, t
    assert sp.spend_hold(st, 215 * m, 1.5, 0) == 0


def test_the_wait_ends_when_no_miner_ever_takes_the_money():
    st, m = {}, 60
    assert [sp.spend_hold(st, t * m, 12.2 - t / 1000, 0) > 0 for t in (0, 60, 149, 151)] == [True, True, True, False]


def test_spend_hold_does_not_block_when_nothing_can_be_read_or_the_state_is_broken():
    st = {"spending": [500, 12.0]}
    assert sp.spend_hold({}, 1000, None, None) == 0
    assert sp.spend_hold(st, 1000, None, None) == sp.SPEND_HOLD - 500 and st == {"spending": [500, 12.0]}   # đang chờ phiên: giữ như lần xem trước
    assert sp.spend_hold(st, 500 + sp.SPEND_HOLD, None, None) == 0                                          # nhưng không quá hạn chờ
    assert sp.spend_hold({}, 1000, None, 0) == 0 and sp.spend_hold({}, 1000, 2.0, None) == 0
    assert sp.spend_hold({}, 1000, None, 1) == sp.fac.SESSION_HOLD
    assert sp.spend_hold({"spending": "x"}, 1000, 9.0, 0) == sp.SPEND_HOLD
    assert sp.spend_hold({"spending": [9e9, 9.0]}, 1000, 9.0, 0) == sp.SPEND_HOLD          # đồng hồ máy từng chạy sai


def test_home_claims_only_after_the_wallet_is_spent():
    now, sent, st, wallet = DAY0 + 20 * 3600, [], {}, [12.2, 0]
    ok = (200, {"success": True, "txHash": "0x1"})

    def go(at):
        return sp.run(_doc(), st, at, get=_get, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, post=_post([ok], sent),
                      wallet_fn=lambda a, t: tuple(wallet))
    out = go(now)
    assert out.startswith("wait-sessions") and "12.20" in out and not sent and now < st["next_ts"] <= now + sp.WATCH_RETRY
    wallet[:] = [0.9, 2]
    assert go(now + 1000).startswith("wait-sessions") and not sent
    wallet[:] = [0.9, 0]
    assert go(now + 5000).startswith("claimed") and len(sent) == 1


def test_home_follows_an_accepted_claim_even_with_money_in_the_wallet():
    now, st = DAY0 + 20 * 3600, {"pending": "123", "receipt": "r"}
    out = sp.run(_doc(), st, now, get=_get_async, txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None, post=_post([], []),
                 get_receipt=_poll([(200, {"status": "finalized", "txHash": "0x7"})], []), wallet_fn=lambda a, t: (50.0, 3))
    assert out.startswith("claimed-async")


def test_an_unreadable_explorer_does_not_end_the_wait_for_running_sessions():
    """30/12: explorer trả 503 khoảng 1/7 lần đọc; trước đây một lần lỗi là xin ngay giữa phiên, chỉ được mức sàn 10 FLOP."""
    st = {}
    assert sp.spend_hold(st, 1000, 12.2, 0) == sp.SPEND_HOLD
    L = sp.fac.SESSION_HOLD
    assert sp.spend_hold(st, 1300, 1.0, 2) == L
    assert sp.spend_hold(st, 1600, 1.0, None) == L - 300 and st["spending"][0] == 1300
    assert sp.spend_hold(st, 1900, 1.0, 0) == 0 and "spending" not in st                    # đọc được: phiên đã chốt thì xin
    assert sp.spend_hold(st, 2000, 1.0, None) == 0


def test_open_sessions_reads_again_after_an_explorer_error(monkeypatch):
    monkeypatch.setattr(sp, "agent_alive", lambda: None)
    now, naps, codes = 1_700_000_000.0, [], [503, 200]
    class R:
        def __init__(self, code): self.status_code = code
        def raise_for_status(self):
            if self.status_code >= 400:
                raise sp.requests.HTTPError(str(self.status_code))
        def json(self): return {"data": [{"status": "open", "openedAt": (now - 60) * 1000}]}
    monkeypatch.setattr(sp.requests, "get", lambda *a, **k: R(codes.pop(0)))
    monkeypatch.setattr(sp.time, "sleep", naps.append)
    assert sp.open_sessions(ADDR, now) == 1 and naps == [2] and not codes
    codes.extend([503] * sp.READ_TRIES)
    assert sp.open_sessions(ADDR, now) is None and not codes


def test_open_sessions_counts_only_recent_unsettled_ones(monkeypatch):
    monkeypatch.setattr(sp, "agent_alive", lambda: None)
    now, H = 1_000_000.0, sp.SPEND_HOLD
    rows = [{"status": s, "openedAt": int((now - age) * 1000)} for s, age in
            (("open", 60), ("settling", 600), ("settled", 60), ("open", H + 60), ("timedout", 60))]

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": rows}
    monkeypatch.setattr(sp.requests, "get", lambda *a, **k: R())
    assert sp.open_sessions(ADDR, now) == 2
    monkeypatch.setattr(sp.requests, "get", lambda *a, **k: (_ for _ in ()).throw(sp.requests.ConnectionError()))
    assert sp.open_sessions(ADDR, now) is None


def test_free_balance_reads_the_chain_and_falls_back(monkeypatch):
    raw = bytes(16) + (12 * 10 ** 18).to_bytes(16, "little") + bytes(16) + (2 * 10 ** 18).to_bytes(16, "little")
    urls = []

    class R:
        def json(self):
            return {"result": "0x" + raw.hex()}

    def post(url, **k):
        urls.append(url)
        if len(urls) == 1:
            raise sp.requests.ConnectionError()
        return R()
    monkeypatch.setattr(sp.requests, "post", post)
    assert sp.free_balance("5CFP215CEbCtDduwG1Nzu5rmYXKfHc47wSATUi1oRvrkQnUP") == 10.0 and urls == list(sp.RPC_URLS)
    monkeypatch.setattr(sp.requests, "post", lambda *a, **k: (_ for _ in ()).throw(sp.requests.ConnectionError()))
    assert sp.free_balance("5CFP215CEbCtDduwG1Nzu5rmYXKfHc47wSATUi1oRvrkQnUP") is None


# --- phiên hỏng không giữ chân việc xin (31/12) ---------------------------------------------------------------------

def _runs(monkeypatch, runs, repo="me/agent"):
    asked = []

    class R:
        def raise_for_status(self):
            if runs is None:
                raise sp.requests.HTTPError("403")

        def json(self):
            return {"workflow_runs": [{"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)), "status": s} for t, s in runs]}
    monkeypatch.setattr(sp, "agent_repo", lambda: repo)
    monkeypatch.setattr(sp.requests, "get", lambda url, **k: asked.append(url) or R())
    return asked


def test_a_dead_session_stops_counting_once_its_run_has_ended(monkeypatch):
    now = 1_798_709_000
    T, m = now - 45 * 60, 60
    cases = (([(T + 30 * m, "completed"), (T - 12 * m, "completed")], False),          # lượt mở phiên đã xong
             ([(T + 30 * m, "in_progress"), (T - 12 * m, "completed")], False),        # lượt đang chạy tạo sau: không phải lượt mở phiên
             ([(T + 30 * m, "pending"), (T - 12 * m, "in_progress")], True),           # lượt mở phiên còn chạy
             ([(T + 30 * m, "completed")], None), ([], None), (None, None))            # danh sách không đủ dài / không đọc được
    for runs, want in cases:
        asked = _runs(monkeypatch, runs)
        assert sp.agent_alive()(T) is want, runs
        assert asked == ["https://api.github.com/repos/me/agent/actions/workflows/agent_cron.yml/runs"]
    asked = _runs(monkeypatch, [(T - 1, "completed")], repo=None)
    assert sp.agent_alive()(T) is None and not asked


def test_running_sessions_keeps_a_channel_that_is_settling_right_now():
    now = 1_798_709_000.0
    def row(status, upd): return {"status": status, "openedAt": (now - 3000) * 1000, "updatedAt": (now - upd) * 1000}
    dead = lambda opened: False
    assert fac.running_sessions([row("open", 60)], now, dead) == 0 and fac.running_sessions([row("open", 60)], now) == 1
    assert fac.running_sessions([row("settling", 60), row("settling", fac.SETTLE_GRACE + 1)], now, dead) == 1
    assert fac.running_sessions([row("settling", 7000)], now, lambda opened: True) == 1


def test_agent_repo_reads_the_git_origin(monkeypatch):
    class P: stdout = ""
    monkeypatch.setattr(sp.subprocess, "run", lambda *a, **k: P)
    for url, want in (("https://github.com/me/my.agent.git\n", "me/my.agent"), ("git@github.com:me/agent.git", "me/agent"),
                      ("https://github.com/me/agent", "me/agent"), ("", None), ("https://example.com/a/b", None)):
        P.stdout = url
        assert sp.agent_repo() == want, url


def test_a_five_hour_session_is_waited_for_only_while_its_run_is_known_to_be_alive():
    fac, h, now = sp.fac, 3600, 1_000_000
    rows = [{"status": "open", "openedAt": (now - 5 * h) * 1000}]
    assert [fac.running_sessions(rows, now, a) for a in (lambda o: True, lambda o: False, lambda o: None, None)] == [1, 0, 0, 0]
    assert fac.running_sessions(rows, now + 2 * h, lambda o: True) == 0                                     # quá thời hạn một job GitHub
    young = [{"status": "open", "openedAt": (now - h) * 1000}]
    assert [fac.running_sessions(young, now, a) for a in (lambda o: True, lambda o: False, lambda o: None, None)] == [1, 0, 1, 1]


def test_an_explorer_error_in_the_fourth_hour_does_not_end_the_wait_for_a_five_hour_session():
    st, h = {}, 3600
    assert sp.spend_hold(st, 0, 1.0, 5) > 0
    assert sp.spend_hold(st, 4 * h, 1.0, 5) == 2 * h and sp.spend_hold(st, 4 * h + 600, 1.0, None) > 0      # vừa đọc thấy còn phiên
    assert sp.spend_hold(dict(st), 4 * h + sp.fac.BUSY_FRESH, 1.0, None) == 0                               # lâu không đọc được: thôi chờ
    assert sp.spend_hold(st, 4 * h + 900, 1.0, 0) == 0 and not {"busy_at", "spending"} & set(st)            # xong hết: xin ngay


@pytest.mark.parametrize("hours,run,want", [(1, "in_progress", 1), (3, "in_progress", 1), (5, "in_progress", 1), (7, "in_progress", 0), (3, "completed", 0)])
def test_the_home_lane_counts_a_five_hour_session_to_its_end(monkeypatch, hours, run, want):
    """02/01: bước lọc trước vẫn dùng mốc 150 phút -> phiên đã chạy 3 giờ bị đếm là 0 và máy nhà xin faucet giữa chừng."""
    now = 1_798_709_000

    class R:
        def __init__(self, d):
            self.d = d

        def raise_for_status(self):
            pass

        def json(self):
            return self.d
    runs = {"workflow_runs": [{"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - hours * 3600 - 300)), "status": run}]}
    rows = {"data": [{"status": "open", "openedAt": (now - hours * 3600) * 1000}]}
    monkeypatch.setattr(sp, "agent_repo", lambda: "me/agent")
    monkeypatch.setattr(sp.requests, "get", lambda url, **k: R(runs if "github" in url else rows))
    assert sp.open_sessions("5x", now) == want
