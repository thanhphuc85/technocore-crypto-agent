"""tools/presign_faucet.py + tools/send_presigned_claim.py: ký sẵn không lưu seed; gửi đúng giờ, giữ nonce khi faucet
bận, thử lại mỗi 20 giây có giới hạn, không gõ lặp khi bị từ chối, nạp lại khi đã chi đủ từ lần nhận trước (không chờ 24 giờ)."""
import importlib.util
import json
from pathlib import Path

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
    assert st["next_ts"] == now + sum(naps) + sp.PAUSE_SEC
    sent2 = []                                                  # lượt lịch sau: CÙNG nonce dù đã có khung mới hơn
    sp.run(_doc(), st, now + 3700, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent2),
           txs_fn=lambda a: [])
    assert sent2[0]["nonce"] == sent[0]["nonce"]


def test_busy_faucet_retries_every_20s_bounded_then_keeps_the_same_nonce():
    sent, naps, st = [], [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "faucet_busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None)
    assert out == "busy-retry-later" and len(sent) == sp.TRIES and naps == [sp.PAUSE_SEC] * (sp.TRIES - 1)
    assert len({b["nonce"] for b in sent}) == 1 and st["pending"] == sent[0]["nonce"]
    assert st["next_ts"] == now + sum(naps) + sp.PAUSE_SEC
    sent2 = []                                                  # đợt sau: CÙNG nonce dù đã có khung mới hơn
    out2 = sp.run(_doc(), st, now + 3700, get=_get, post=_post([(200, {"success": True, "txHash": "0x1"})], sent2),
                  txs_fn=lambda a: [])
    assert out2.startswith("claimed") and sent2[0]["nonce"] == sent[0]["nonce"] and "busy_nonce" not in st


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
    assert st["next_ts"] == now + sp.REFUSE_WAIT_BY_REASON["agent_spend_missing"]


def test_never_sends_a_nonce_lower_than_one_already_used():
    # Khung cũ hơn (vẫn trong 6 giờ) chưa dùng nhưng nonce thấp hơn nonce vừa bị faucet_busy -> không gửi.
    st = {"used": [str((DAY0 + 19 * 3600 + 5 * 60) * 1000)]}
    assert sp.pick(_doc(), st, DAY0 + 20 * 3600) is None
    assert sp.pick(_doc(), st, DAY0 + 20 * 3600 + 5 * 60)["nonce"] == str((DAY0 + 20 * 3600 + 5 * 60) * 1000)


def test_transfer_failed_and_spend_missing_retry_sooner_than_six_hours():
    for reason, wait in (("transfer_failed", 3600), ("agent_spend_missing", 1800)):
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


def test_async_transfer_failed_moves_to_a_higher_nonce_in_an_hour():
    sent, st = [], {}
    now = DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get_async, post=_post([(202, {"status": "pending", "receipt": "r"})], sent),
                 txs_fn=lambda a: [], sleep=lambda s: None, log=lambda m: None,
                 get_receipt=_poll([(502, {"status": "transfer_failed"})], []))
    assert out == "refused:502:transfer_failed" and sent[0]["nonce"] in st["used"] and "receipt" not in st
    assert st["next_ts"] == now + sp.POLL_MIN_SEC + 3600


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


def test_continuous_run_fits_the_scheduled_task():
    # tác vụ mỗi 5 phút, dừng sau 25 phút: lượt xong ngay trước lần chạy thứ 3 và còn giờ hỏi biên nhận
    assert 0 < 900 - sp.RUN_SEC <= 60 and sp.RUN_SEC + sp.POLL_TRIES * sp.POLL_MAX_SEC < 25 * 60
    assert fac.claim_window(sp.HOME_WINDOW) is None


def test_home_sends_back_to_back_runs_and_never_before_the_asked_wait():
    """Hai lượt lịch liên tiếp: giữa hai lần gửi bất kỳ >= giờ faucet hẹn và không có khoảng nghỉ dài."""
    for ask in (21, 29, 36):
        t, st, at = [0.0], {}, []

        def post(url, body, t=t, at=at, ask=ask):
            at.append(t[0])
            t[0] += .5
            return 503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": ask}, {}

        def nap(sec, t=t):
            t[0] += sec
        for k in range(2):
            t[0] = DAY0 + 20 * 3600 + 4 * 60 + 30 + k * 900
            assert int(st.get("next_ts") or 0) - t[0] <= sp.NEAR_SEC
            t[0] = max(t[0], int(st.get("next_ts") or 0))
            out = sp.run(_doc(), st, t[0], get=_get, post=post, txs_fn=lambda a: [], sleep=nap, log=lambda m: None, clock=lambda t=t: t[0])
            assert out == "busy-retry-later" and st["pending"]
        gaps = [b - a for a, b in zip(at, at[1:])]
        assert min(gaps) >= ask and max(gaps) <= 90 and len(at) >= 2 * (sp.RUN_SEC // (ask + 2))


def test_main_waits_for_a_near_due_time_instead_of_skipping_the_run(monkeypatch, tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps(_doc()), encoding="utf-8")
    for left, slept in ((40, True), (400, False), (-5, False)):
        (tmp_path / "p_state.json").write_text(json.dumps({"next_ts": 1000 + left}), encoding="utf-8")
        naps = []
        monkeypatch.setattr(sp.time, "time", lambda: 1000.0)
        monkeypatch.setattr(sp.time, "sleep", naps.append)
        monkeypatch.setattr(sp, "run", lambda *a, **k: "x")
        assert sp.main(["--file", str(f)]) == 0 and bool(naps) is slept


# --- Khung giờ máy nhà (13/12) + 409 nonce_reused (làn Actions đã dùng nonce cao hơn) ---

HOME_W = fac.claim_window("4-14")                             # chia khung vẫn dùng được qua biến môi trường


def test_home_window_matches_task_schedule_and_presigned_slots():
    assert HOME_W == (240, 840)
    for h in range(24):                                        # chữ ký HH:05Z và lượt :04:29 / :24:29 / :44:29
        assert fac.in_window(DAY0 + h * 3600 + 5 * 60, HOME_W)
        assert fac.in_window(DAY0 + h * 3600 + 4 * 60 + 29, HOME_W)
    # 20 lần x PAUSE_SEC bắt đầu :04:29 xong trước khi hết khung (phút 14)
    assert fac.in_window(DAY0 + 4 * 60 + 29 + 19 * sp.PAUSE_SEC, HOME_W)


def test_home_outside_window_sends_nothing():
    sent, st = [], {}
    now = DAY0 + 20 * 3600 + 16 * 60                           # phút 16 của chu kỳ: khung làn Actions
    out = sp.run(_doc(), st, now, get=_get, post=_post([], sent), txs_fn=lambda a: [], window=HOME_W)
    assert out == "window-wait" and sent == [] and "pending" not in st
    assert st["next_ts"] == DAY0 + 20 * 3600 + 20 * 60 + 240


def test_home_burst_stops_at_window_end_then_next_window():
    sent, naps, st = [], [], {}
    now = DAY0 + 20 * 3600 + 11 * 60                           # phút 11: còn 3 phút khung
    out = sp.run(_doc(), st, now, get=_get, post=_post([(503, {"reason": "faucet_busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=naps.append, log=lambda m: None, window=HOME_W)
    n = sum(1 for k in range(12) if fac.in_window(now + k * sp.PAUSE_SEC, HOME_W))
    assert 1 < n < sp.TRIES
    assert out == "busy-retry-later" and len(sent) == n and st["pending"] == sent[0]["nonce"]
    assert st["next_ts"] == DAY0 + 20 * 3600 + 20 * 60 + 240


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


def test_home_502_without_a_reason_keeps_the_receipt_then_resends_the_same_nonce():
    now, sent, logs = DAY0 + 20 * 3600, [], []
    nonce = _doc()["claims"][0]["nonce"]
    for data in (None, {}, {"error": "Bad gateway"}):
        st = {"pending": nonce, "receipt": "rcpt-SECRET"}
        assert _resume(st, now, (502, data), logs=logs) == "async-poll-retry:502"
        assert st["receipt"] == "rcpt-SECRET" and st["pending"] == nonce and nonce not in st.get("used", [])
        assert st["next_ts"] == now + sp.POLL_ERROR_WAIT
    assert any("chưa rõ (502" in m for m in logs) and not any("SECRET" in m for m in logs)
    later = now + fac.UNCLEAR_MAX
    out = _resume(st, later, (502, None), sent=sent, post=[(200, {"success": True, "txHash": "0x5"})])
    assert out.startswith("claimed") and sent[0]["nonce"] == nonce and "unclear_ts" not in st


def test_home_transfer_failed_in_reason_is_final_and_logged():
    now, logs = DAY0 + 20 * 3600, []
    st = {"pending": "123", "receipt": "r", "unclear_ts": now - 60}
    out = _resume(st, now, (502, {"status": "failed", "reason": "transfer_failed"}), logs=logs)
    assert out == "refused:502:transfer_failed"
    assert "123" in st["used"] and not {"receipt", "pending", "unclear_ts"} & set(st) and st["next_ts"] == now + 3600
    assert any("transfer_failed" in m for m in logs)


def test_home_post_answered_502_transfer_failed_is_not_resent_in_the_burst():
    sent, st, now = [], {}, DAY0 + 20 * 3600
    out = sp.run(_doc(), st, now, get=_get, txs_fn=lambda a: [], sleep=lambda s: 1 / 0,
                 post=_post([(502, {"reason": "transfer_failed"})], sent))
    assert out == "refused:502:transfer_failed" and len(sent) == 1 and sent[0]["nonce"] in st["used"]
    assert st["next_ts"] == now + 3600


# --- Chờ đúng số giây faucet hẹn, tối thiểu 20 (23/12) ---

def test_home_burst_waits_what_the_faucet_asks():
    now, sent, naps, logs, st = DAY0 + 20 * 3600, [], [], [], {}
    ans = [(503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": w}) for w in (31, 28, 1)]
    ans += [(503, {"reason": "faucet_busy"}), (200, {"success": True, "txHash": "0x1"})]
    out = sp.run(_doc(), st, now, get=_get, post=_post(ans, sent), txs_fn=lambda a: [], sleep=naps.append, log=logs.append)
    assert out.startswith("claimed") and naps == [31, 28, 20, sp.PAUSE_SEC] and len({b["nonce"] for b in sent}) == 1
    assert "chờ 31s (faucet hẹn 31s)" in logs[0] and "không hẹn" in logs[3]


def test_home_burst_fits_the_window_and_a_long_wait_is_not_cut_short():
    ans = (503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": 31})
    now, sent, st = DAY0 + 20 * 3600 + 4 * 60 + 44, [], {}
    sp.run(_doc(), st, now, get=_get, post=_post([ans] * sp.TRIES, sent), txs_fn=lambda a: [], sleep=lambda s: None,
           log=lambda m: None, window=HOME_W)
    assert len(sent) >= 17 and st["next_ts"] == DAY0 + 20 * 3600 + 24 * 60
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
    assert out.startswith("claimed") and len(sent) == 2 and naps == [10, 10, sp.PAUSE_SEC, 10]
    assert any(f"[1/{sp.TRIES}]" in m for m in logs) and sum("mở lại" in m for m in logs) == 2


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
        t[0] += sec + 15                                           # mạng chậm: mỗi vòng tốn thêm 15 giây
    out = sp.run(_doc(), {}, now, get=_get, post=_post([(503, {"reason": "faucet_busy"})] * sp.TRIES, sent),
                 txs_fn=lambda a: [], sleep=slow, log=lambda m: None, window=HOME_W, clock=lambda: t[0])
    assert out == "busy-retry-later" and len(sent) < sp.TRIES and fac.in_window(t[0], HOME_W)
