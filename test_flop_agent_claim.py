"""Làn agent của faucet testnet (flop_agent_claim): kiểm mạng trước khi ký, đúng chuỗi ký, giữ nonce khi chưa có
kết quả cuối, thử bản <Bytes> đúng một lần, không gõ lặp khi bị từ chối."""
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

import flop_agent_claim as fac

KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
ADDR = "5CFP215CEbCtDduwG1Nzu5rmYXKfHc47wSATUi1oRvrkQnUP"
GEN = fac.DEFAULT_GENESIS
NOW = 1_795_600_000.0
CHAIN = {"network": "testnet", "genesisHash": GEN}
LIMITS = {"faucet": {"status": "open", "agent": {"claimPath": "/v1/testnet/agent-claims", "grantFlop": 10}}}


def _get(chain=CHAIN, limits=LIMITS, calls=None):
    def g(url):
        if calls is not None:
            calls.append(url)
        return (200, chain) if url.endswith("/chain") else (200, limits)
    return g


def _post(responses, sent):
    it = iter(responses)

    def p(url, body):
        sent.append((url, body))
        st, data, hdr = next(it)
        return st, data, hdr or {}
    return p


def _verify(sig_hex, msg):
    Ed25519PublicKey.from_public_bytes(KEY.public_key().public_bytes_raw()).verify(bytes.fromhex(sig_hex[2:]), msg)


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_AGENT_CLAIM", raising=False)
    assert fac.enabled() is False


def test_claim_signs_exact_official_message_and_schedules_next_day():
    sent = []
    ok = (200, {"success": True, "amount": 10, "tier": "anon_agent", "txHash": "0xabc", "status": "included"}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([ok], sent))
    assert out == "claimed" and "10 FLOP" in alert
    url, body = sent[0]
    assert url == "https://faucet.flop.network/v1/testnet/agent-claims"
    assert set(body) == {"address", "nonce", "signature"} and body["address"] == ADDR
    assert body["nonce"] == str(int(NOW * 1000))
    _verify(body["signature"], f"flop-faucet-agent/v1|{GEN}|{ADDR}|{body['nonce']}".encode())
    assert rec["nonce"] is None and rec["next_ts"] == int(NOW) + fac.REFILL_RETRY and rec["claims"][-1]["tx"] == "0xabc"
    assert rec["at"] == int(NOW)
    # Lượt kế tiếp TRƯỚC giờ hẹn (luật nạp lại 11/12: hẹn REFILL_RETRY, không còn 24 giờ): không gọi mạng.
    calls = []
    rec2, out2, _ = fac.run_step(rec, KEY, ADDR, NOW + fac.REFILL_RETRY - 60, _get(calls=calls), _post([], []))
    assert out2 == "wait" and calls == []


def test_wrong_network_or_genesis_never_signs():
    for chain in ({"network": "devnet", "genesisHash": GEN}, {"network": "testnet", "genesisHash": "0x99c1"}):
        sent = []
        rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(chain=chain), _post([], sent))
        assert out.startswith("chain-mismatch") and sent == [] and rec["next_ts"] == int(NOW) + 3600


def test_a_faucet_error_is_not_a_wrong_network():
    # 25/12 17:57Z: /chain trả lỗi tạm -> bị ghi "chain-mismatch" và nghỉ 1 giờ dù mạng không đổi.
    ok = _get()
    for bad, reply in (("/chain", (502, None)), ("/chain", (503, {"error": "x"})), ("/chain", (200, None)), ("/limits", (503, None)),
                       ("/limits", (200, None))):
        sent = []
        get = lambda u, bad=bad, reply=reply: reply if u.endswith(bad) else ok(u)  # noqa: E731
        rec, out, alert = fac.run_step({"nonce": str(int(NOW) * 1000)}, KEY, ADDR, NOW, get, _post([], sent))
        assert out.startswith("error-read:http") and sent == [] and alert is None
        assert rec["next_ts"] == int(NOW) + fac.READ_RETRY and rec["nonce"] == str(int(NOW) * 1000)


@pytest.mark.parametrize("bad", ["/chain", "/limits"])
def test_a_read_timeout_does_not_cost_a_whole_claim_window(bad):
    # 01/01 08:07Z: đọc faucet hết giờ chờ -> nghỉ 15 phút, lỡ trọn khung 08:11-08:21Z.
    ok, sent = _get(), []

    def get(u):
        if u.endswith(bad):
            raise TimeoutError("read")
        return ok(u)
    rec, out, alert = fac.run_step({"nonce": str(int(NOW) * 1000)}, KEY, ADDR, NOW, get, _post([], sent))
    assert out == "error-read:TimeoutError" and sent == [] and alert is None and rec["nonce"] == str(int(NOW) * 1000)
    calls = []
    assert fac.run_step(rec, KEY, ADDR, NOW + 30, _get(calls=calls), _post([], []))[1] == "wait" and calls == []
    fac.run_step(rec, KEY, ADDR, NOW + 240, _get(calls=calls), _post([(503, {"error": "faucet_busy"})] * 40, sent), sleep=lambda s: None)
    assert calls and sent


def test_closed_or_low_balance_faucet_waits_without_posting():
    sent = []
    lim = {"faucet": {"status": "low_balance", "agent": {"claimPath": "/v1/testnet/agent-claims"}}}
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(limits=lim), _post([], sent))
    assert out == "faucet-closed:low_balance" and sent == []


def test_retry_later_keeps_the_same_nonce():
    sent = []
    busy = (503, {"success": False, "reason": "indexer_unavailable", "retryAfterSeconds": 60}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy], sent))
    assert out.startswith("retry:503") and rec["nonce"] == sent[0][1]["nonce"] and rec["next_ts"] == int(NOW) + 60
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 400, _get(), _post([ok], sent))
    assert out == "claimed" and sent[1][1]["nonce"] == sent[0][1]["nonce"]


def test_faucet_busy_is_final_and_next_try_signs_a_higher_nonce():
    # llms.txt 08/12: "A faucet_busy refusal means nothing was paid [...] Wait retryAfterSeconds, then sign a higher
    # nonce." Fork huongswt 07/12: 129 lượt liền gửi lại cùng nonce khi bận.
    sent = []
    busy = (503, {"success": False, "reason": "faucet_busy", "retryAfterSeconds": 30}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy], sent))
    assert out == "busy-new-nonce:503" and rec["nonce"] is None and alert is None
    assert rec["next_ts"] == int(NOW) + 60                      # retryAfterSeconds 30 -> tối thiểu 60 s
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 61, _get(), _post([ok], sent))
    assert out == "claimed" and int(sent[1][1]["nonce"]) > int(sent[0][1]["nonce"])


def test_faucet_busy_without_retry_after_waits_busy_retry():
    sent = []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([(503, {"reason": "faucet_busy"}, None)], sent))
    assert out == "busy-new-nonce:503" and rec["next_ts"] == int(NOW) + fac.BUSY_RETRY


def test_faucet_busy_after_grant_pending_keeps_the_reserved_nonce():
    sent = []
    pend = (503, {"reason": "grant_pending"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([pend], sent))
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 400, _get(), _post([(503, {"reason": "faucet_busy"}, None)], sent))
    assert out.startswith("retry:503:faucet_busy") and rec["nonce"] == sent[0][1]["nonce"] == sent[1][1]["nonce"]


def test_spend_missing_and_transfer_failed_retry_sooner_than_six_hours():
    for reason, wait in (("agent_spend_missing", 1800), ("transfer_failed", 900)):
        rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([(403, {"reason": reason}, None)], []))
        assert out == f"refused:403:{reason}" and rec["nonce"] is None and rec["next_ts"] == int(NOW) + wait


def test_network_error_keeps_nonce():
    def boom(url, body):
        raise TimeoutError()
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), boom)
    assert out == "error-post:TimeoutError" and rec["nonce"] and rec["next_ts"] == int(NOW) + fac.NETWORK_RETRY


def test_bad_signature_tries_bytes_wrapper_once_then_pauses():
    sent = []
    bad = (401, {"success": False, "reason": "claim_signature_invalid", "error": "Sign the claim"}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([bad, bad], sent))
    assert out == "sig-unsupported" and len(sent) == 2 and alert
    n0, n1 = sent[0][1]["nonce"], sent[1][1]["nonce"]
    assert int(n1) > int(n0)                                     # nonce mới sau kết quả cuối
    _verify(sent[0][1]["signature"], f"flop-faucet-agent/v1|{GEN}|{ADDR}|{n0}".encode())
    _verify(sent[1][1]["signature"], f"<Bytes>flop-faucet-agent/v1|{GEN}|{ADDR}|{n1}</Bytes>".encode())
    assert rec["next_ts"] == int(NOW) + fac.SIG_FAIL_PAUSE


def test_wrapped_variant_is_remembered_after_it_works():
    sent = []
    bad = (401, {"success": False, "reason": "claim_signature_invalid"}, None)
    ok = (200, {"success": True, "amount": 10, "txHash": "0x2"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([bad, ok], sent))
    assert out == "claimed" and rec["variant"] == "wrapped"
    sent2 = []
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 2 * 86400, _get(), _post([ok], sent2))
    n = sent2[0][1]["nonce"]
    _verify(sent2[0][1]["signature"], f"<Bytes>flop-faucet-agent/v1|{GEN}|{ADDR}|{n}</Bytes>".encode())


def test_refusal_backs_off_and_alerts_only_once_per_reason():
    sent = []
    no = (403, {"success": False, "reason": "rollover_requires_spend", "error": "Spend your last grant first"}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([no], sent))
    assert out == "refused:403:rollover_requires_spend" and alert and rec["nonce"] is None
    assert rec["next_ts"] == int(NOW) + fac.REFUSE_MIN
    rec, out, alert = fac.run_step(rec, KEY, ADDR, NOW + fac.REFUSE_MIN, _get(), _post([no], sent))
    assert alert is None


def test_429_without_wait_backs_off_an_hour_and_respects_retry_after():
    sent = []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([(429, {"reason": "ip_limit"}, None)], sent))
    assert rec["next_ts"] == int(NOW) + 3600
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(),
                               _post([(429, {"reason": "ip_limit"}, {"Retry-After": "7200"})], sent))
    assert rec["next_ts"] == int(NOW) + 7200


def test_absurd_amount_is_not_recorded_as_a_number():
    sent = []
    ok = (200, {"success": True, "amount": 10 * 10**18, "txHash": "0x3"}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([ok], sent))
    assert out == "claimed" and rec["claims"][-1]["amount"] is None and "nhận ? FLOP" in alert


def test_step_is_wired_and_state_is_durable(monkeypatch):
    import agent_cron as ac
    assert "testnet_claim" in ac.DURABLE_STATE_KEYS
    monkeypatch.delenv("FLOP_FAUCET_AGENT_CLAIM", raising=False)
    assert ac.testnet_claim_step({}, KEY) == "off"
    monkeypatch.setenv("FLOP_FAUCET_AGENT_CLAIM", "on")
    monkeypatch.setenv("FLOP_FAUCET_ENABLED", "on")
    assert ac.faucet_step({}, KEY, "did:key:x") == "agent-claim-lane"      # không gửi đường /fund cũ


# --- faucet trả lỗi nhưng đã chuyển tiền (testnet 26/11: 502 mà vẫn có 10 FLOP lúc 19:25Z) ------------------

OTHER = "5CcDr5BcVWGqdyk7EK3S43PPd4E1yTFHPMGjtjqvRLttgXtw"
TEN = "10,000,000,000,000,000,000"


def _batch(ts, dest=ADDR, value=TEN, sender=OTHER, success=True, h="0xfeed"):
    calls = [{"args": {"dest": {"Id": "5FRACSaeCy7FUT5pojwtfWoKVFjSLDFp1XmGJ7mYk88WUU71"}, "value": TEN},
              "method": "transferKeepAlive", "section": "balances"},
             {"args": {"dest": {"Id": dest}, "value": value}, "method": "transferKeepAlive", "section": "balances"}]
    return {"hash": h, "method": "batchAll", "section": "utility", "sender": sender, "params": [calls],
            "success": success, "timestamp": str(int(ts * 1000))}


def test_incoming_grants_reads_batched_and_direct_transfers_to_us_only():
    direct = {"hash": "0xd1", "method": "transferKeepAlive", "section": "balances", "sender": OTHER,
              "params": [{"Id": ADDR}, "2,500,000,000,000,000,000"], "success": True, "timestamp": str(int(NOW * 1000))}
    own = dict(_batch(NOW), sender=ADDR, hash="0xown")
    failed = _batch(NOW, success=False, h="0xbad")
    others = _batch(NOW, dest=OTHER, h="0xoth")
    gs = fac.incoming_grants([_batch(NOW), direct, own, failed, others, "junk"], ADDR)
    assert [(g["tx"], g["amount"]) for g in gs] == [("0xfeed", 10.0), ("0xd1", 2.5)]


def _retry502():
    return (502, None, None)


def test_502_but_paid_on_chain_is_recorded_and_waits_a_day():
    sent = []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_retry502()], sent))
    assert out.startswith("retry:502") and rec["nonce"]
    paid_at = NOW + 120
    calls = []
    rec2, out2, alert = fac.run_step(rec, KEY, ADDR, NOW + 1000, _get(calls=calls), _post([], []),
                                     grants_fn=lambda a: [_batch(paid_at)])
    assert out2 == "claimed-onchain" and "10 FLOP" in alert and calls == []
    assert rec2["nonce"] is None and rec2["last_ok_ts"] == int(paid_at)
    assert rec2["next_ts"] == int(NOW + 1000) + fac.REFILL_RETRY and rec2["claims"][-1]["tx"] == "0xfeed"
    rec3, out3, _ = fac.run_step(rec2, KEY, ADDR, NOW + 1200, _get(), _post([], []),
                                 grants_fn=lambda a: [_batch(paid_at)])
    assert out3 == "wait"


def test_grant_older_than_the_pending_nonce_or_already_known_is_ignored():
    sent = []
    rec, _, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_retry502()], sent))
    sent2 = []
    rec2, out2, _ = fac.run_step(rec, KEY, ADDR, NOW + 1000, _get(), _post([_retry502()], sent2),
                                 grants_fn=lambda a: [_batch(NOW - 3 * 3600)])
    assert out2.startswith("retry:502") and sent2[0][1]["nonce"] == rec["nonce"]        # vẫn giữ nonce


def test_grant_lookup_error_falls_back_to_posting():
    rec, _, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_retry502()], []))

    def boom(a):
        raise RuntimeError("explorer down")
    sent = []
    _, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 1000, _get(), _post([_retry502()], sent), grants_fn=boom)
    assert out.startswith("retry:502") and len(sent) == 1


def test_pending_nonce_is_replaced_after_max_age():
    rec, _, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_retry502()], []))
    old = rec["nonce"]
    sent = []
    later = NOW + fac.NONCE_MAX_AGE + 60
    fac.run_step(rec, KEY, ADDR, later, _get(), _post([_retry502()], sent), grants_fn=lambda a: [])
    assert sent[0][1]["nonce"] != old and int(sent[0][1]["nonce"]) >= int(later * 1000)


def test_dust_transfer_after_a_502_is_not_taken_as_the_grant():
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_retry502()], []))
    dust = {"hash": "0xdust", "method": "transferKeepAlive", "section": "balances", "sender": OTHER,
            "params": [{"Id": ADDR}, "1,000,000,000,000,000"], "success": True, "timestamp": str(int((NOW + 60) * 1000))}
    rec2, out2, _ = fac.run_step(rec, KEY, ADDR, NOW + 1000, _get(), _post([_retry502()], []), grants_fn=lambda a: [dust])
    assert out2 != "claimed-onchain" and not rec2.get("last_ok_ts")


def test_grant_pending_then_429_on_the_same_nonce_counts_as_claimed():
    sent = []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([(503, {"reason": "grant_pending"}, None)], sent))
    assert out.startswith("retry:503:grant_pending") and rec["nonce"] and rec["queued"] == rec["nonce"]
    nonce = rec["nonce"]
    rec2, out2, alert = fac.run_step(rec, KEY, ADDR, NOW + 600, _get(), _post([(429, {}, None)], sent))
    assert out2 == "claimed-queued" and sent[1][1]["nonce"] == nonce and rec2["last_ok_ts"] == int(NOW + 600)
    assert rec2["next_ts"] == int(NOW + 600) + fac.REFILL_RETRY and "grant_pending" in alert


def test_429_on_a_fresh_nonce_is_still_a_refusal():
    rec, out, _ = fac.run_step({"queued": "123"}, KEY, ADDR, NOW, _get(), _post([(429, {}, None)], []))
    assert out == "refused:429:" and not rec.get("last_ok_ts")


# --- làn bất đồng bộ (asyncClaims, 10/12) ------------------------------------------------------------------------

ACHAIN = dict(CHAIN, asyncClaims=True)


def _rcpt(responses, seen):
    it = iter(responses)

    def g(url, receipt):
        seen.append((url, receipt))
        st, data, hdr = next(it)
        return st, data, hdr or {}
    return g


def test_async_post_keeps_receipt_then_next_run_polls_once_and_claims():
    sent, seen = [], []
    acc = (202, {"status": "pending", "receipt": "rcpt-SECRET"}, {"Retry-After": "5"})
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(ACHAIN), _post([acc], sent),
                                   http_get_receipt=_rcpt([], seen))
    assert sent[0][1]["async"] is True and out == "async-accepted" and alert is None
    assert rec["receipt"] == "rcpt-SECRET" and rec["nonce"] == sent[0][1]["nonce"]
    assert rec["next_ts"] == int(NOW) + fac.ASYNC_POLL_MIN and seen == []          # không ngủ chờ trong lượt
    fin = (200, {"status": "finalized", "txHash": "0xfeed", "amount": 10}, None)
    rec2, out2, alert2 = fac.run_step(rec, KEY, ADDR, NOW + 300, _get(ACHAIN), _post([], sent),
                                      http_get_receipt=_rcpt([fin], seen))
    assert out2 == "claimed-async:finalized" and len(sent) == 1                    # chỉ hỏi, không POST lại
    assert seen == [("https://faucet.flop.network/v1/testnet/agent-claims/status", "rcpt-SECRET")]
    assert "receipt" not in rec2 and rec2["nonce"] is None and rec2["claims"][-1]["tx"] == "0xfeed"
    assert "rcpt-SECRET" not in (alert2 or "") and rec2["next_ts"] == int(NOW + 300) + fac.REFILL_RETRY


def test_async_still_pending_waits_for_retry_after():
    rec = {"nonce": str(int(NOW * 1000) - 60000), "receipt": "r"}
    rec2, out, _ = fac.run_step(rec, KEY, ADDR, NOW, _get(ACHAIN), _post([], []),
                                http_get_receipt=_rcpt([(202, {"status": "pending"}, {"Retry-After": "120"})], []))
    assert out.startswith("async-pending") and rec2["receipt"] == "r" and rec2["next_ts"] == int(NOW) + 120


def test_async_transfer_failed_signs_a_higher_nonce_later():
    rec = {"nonce": str(int(NOW * 1000) - 60000), "receipt": "r"}
    rec2, out, _ = fac.run_step(rec, KEY, ADDR, NOW, _get(ACHAIN), _post([], []),
                                http_get_receipt=_rcpt([(502, {"status": "transfer_failed"}, None)], []))
    assert out == "refused:502:transfer_failed" and rec2["nonce"] is None and "receipt" not in rec2
    assert rec2["next_ts"] == int(NOW) + fac.REFUSE_WAIT_BY_REASON["transfer_failed"]


def test_expired_receipt_resends_the_same_nonce():
    sent = []
    rec = {"nonce": str(int(NOW * 1000) - 5000), "receipt": "old"}
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    rec2, out, _ = fac.run_step(rec, KEY, ADDR, NOW, _get(ACHAIN), _post([ok], sent),
                                http_get_receipt=_rcpt([(404, {}, None)], []))
    assert out == "claimed" and sent[0][1]["nonce"] == rec["nonce"] and "receipt" not in rec2


def test_no_async_without_chain_flag_or_receipt_reader():
    sent = []
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    fac.run_step({}, KEY, ADDR, NOW, _get(CHAIN), _post([ok], sent), http_get_receipt=_rcpt([], []))
    fac.run_step({}, KEY, ADDR, NOW, _get(ACHAIN), _post([ok], sent))
    assert all("async" not in body for _, body in sent)


def test_edge_queue_busy_signs_a_fresh_nonce_at_the_next_burst():
    # `queue: "busy"` = đầy trước khi tới faucet: giữ nonce trong đợt, đợt sau ký mới để luôn cao hơn nonce làn máy nhà
    # (26/12: nonce giữ 2 giờ, lúc lọt cửa nhận 409 nonce_reused).
    sent = []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "90"})
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy], sent))
    assert out == "busy-edge-keep-nonce:503" and rec["nonce"] == sent[0][1]["nonce"]
    assert rec["next_ts"] == int(NOW) + 90
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    rec2, out2, _ = fac.run_step(rec, KEY, ADDR, NOW + 300, _get(), _post([ok], sent))
    assert out2 == "claimed" and int(sent[1][1]["nonce"]) == int((NOW + 300) * 1000) > int(sent[0][1]["nonce"])


def test_a_nonce_that_may_have_reached_the_faucet_is_kept_after_edge_busy(monkeypatch):
    # Hết giờ chờ (có thể đã tới faucet) rồi mới báo đầy ở cổng: phải giữ ĐÚNG nonce đó cho đợt sau.
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "2")
    sent, n = [], [0]

    def post(url, req):
        sent.append(req)
        n[0] += 1
        if n[0] == 1:
            raise TimeoutError("x")
        return (503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "20"}) if n[0] < 4 else \
            (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)

    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), post, sleep=lambda s: None)
    assert out == "busy-edge-keep-nonce:503" and rec["nonce"] == sent[0]["nonce"]
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 1200, _get(), post, sleep=lambda s: None)
    assert out == "claimed" and {r["nonce"] for r in sent} == {sent[0]["nonce"]}


def test_faucet_queue_busy_without_edge_flag_still_signs_a_higher_nonce():
    sent = []
    busy = (503, {"reason": "faucet_busy", "queue": "full"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy], sent))
    assert out == "busy-new-nonce:503" and rec["nonce"] is None


# --- Đợt gửi khi bận (FLOP_FAUCET_BUSY_TRIES > 1): giống máy nhà ---

def test_busy_tries_env_default_and_clamp(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_BUSY_TRIES", raising=False)
    assert fac.busy_tries() == 1
    for raw, want in (("15", 15), ("30", 30), ("99", fac.BUSY_TRIES_MAX), ("0", 1), ("-3", 1), ("abc", 1), ("", 1)):
        monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", raw)
        assert fac.busy_tries() == want


def test_burst_cadence_30_sends_20_seconds_apart():
    # 26/12: tối đa 30 lần như máy nhà, cách nhau 20 giây, mỗi 20 phút một đợt
    assert (fac.BUSY_TRIES_MAX, fac.BUSY_PAUSE_SEC, fac.BUSY_BURST_WAIT) == (30, 20, 1200)
    assert (fac.BUSY_TRIES_MAX - 1) * fac.BUSY_PAUSE_SEC < fac.BUSY_BURST_WAIT


def test_single_try_default_unchanged(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_BUSY_TRIES", raising=False)
    sent, slept = [], []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy], sent), sleep=slept.append, log=lambda m: None)
    assert out == "busy-edge-keep-nonce:503" and len(sent) == 1 and slept == []
    assert rec["next_ts"] == int(NOW) + fac.BUSY_RETRY


def test_burst_edge_busy_resends_same_request_then_rests(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    sent, slept, logs = [], [], []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy] * 15, sent),
                               sleep=slept.append, log=logs.append)
    assert out == "busy-edge-keep-nonce:503" and len(sent) == 15
    assert slept == [fac.BUSY_PAUSE_SEC] * 14 and len(logs) == 14 and "[14/15]" in logs[-1]
    assert len({b["nonce"] for _, b in sent}) == 1 and len({b["signature"] for _, b in sent}) == 1
    assert rec["nonce"] == sent[0][1]["nonce"] and rec["next_ts"] == int(NOW) + fac.BUSY_BURST_WAIT


def test_burst_stops_at_grant(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    sent, slept = [], []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    ok = (200, {"success": True, "amount": 358, "txHash": "0xfeed"}, None)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy, busy, ok], sent),
                                   sleep=slept.append, log=lambda m: None)
    assert out == "claimed" and len(sent) == 3 and len(slept) == 2 and "358" in alert
    assert rec["nonce"] is None and rec["next_ts"] == int(NOW) + fac.REFILL_RETRY


def test_burst_async_accept_stops_and_keeps_receipt(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    sent = []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    acc = (202, {"status": "pending", "receipt": "r1"}, {"Retry-After": "30"})
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(chain={**CHAIN, "asyncClaims": True}), _post([busy, acc], sent),
                               http_get_receipt=lambda u, r: (202, {}, {}), sleep=lambda s: None, log=lambda m: None)
    assert out == "async-accepted" and rec["receipt"] == "r1" and len(sent) == 2
    assert sent[0][1]["nonce"] == sent[1][1]["nonce"] and sent[1][1]["async"] is True


def test_burst_final_busy_signs_higher_nonce_within_burst(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "3")
    sent = []
    busy = (503, {"reason": "faucet_busy", "queue": "full"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy] * 3, sent), sleep=lambda s: None,
                               log=lambda m: None)
    ns = [int(b["nonce"]) for _, b in sent]
    assert out == "busy-new-nonce:503" and ns == sorted(set(ns)) and len(ns) == 3
    assert rec["nonce"] is None and rec["next_ts"] == int(NOW) + fac.BUSY_BURST_WAIT


def test_burst_final_refusal_stops_immediately(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    sent, slept = [], []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    edge429 = (429, None, None)                         # trang chặn của Cloudflare (không phải JSON)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([busy, edge429], sent),
                               sleep=slept.append, log=lambda m: None)
    assert out == "refused:429:" and len(sent) == 2 and len(slept) == 1 and rec["next_ts"] == int(NOW) + slept[0] + 3600


def test_burst_network_errors_keep_nonce(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "2")
    sent = []

    def boom(url, body):
        sent.append(body)
        raise ConnectionError("x")
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), boom, sleep=lambda s: None, log=lambda m: None)
    assert out == "error-post:ConnectionError" and len(sent) == 2 and sent[0]["nonce"] == sent[1]["nonce"]
    assert rec["nonce"] == sent[0]["nonce"] and rec["next_ts"] == int(NOW) + fac.BUSY_BURST_WAIT


def test_burst_wrapped_signature_retry_not_counted(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "2")
    sent = []
    bad = (401, {"reason": "claim_signature_invalid"}, None)
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([bad, busy, busy], sent), sleep=lambda s: None,
                               log=lambda m: None)
    assert out == "busy-edge-keep-nonce:503" and len(sent) == 3


# --- Khung giờ xin (13/12): hai làn không gửi cùng lúc; 409 nonce_reused = ký nonce mới, không chờ 6 giờ ---

CYCLE0 = int(NOW) - int(NOW) % fac.WINDOW_PERIOD          # đầu một chu kỳ 20 phút


def test_claim_window_parse_and_membership():
    assert fac.claim_window("") is None and fac.claim_window("off") is None and fac.claim_window("x") is None
    assert fac.claim_window("5-5") is None and fac.claim_window("25-3") is None
    home, gh = fac.claim_window("4-14"), fac.claim_window("14-4")
    assert home == (240, 840) and gh == (840, 240)
    for m in range(20):
        t = CYCLE0 + m * 60 + 1
        # đúng một làn được gửi ở mỗi phút (trừ SEND_MARGIN cuối mỗi khung: không làn nào)
        assert fac.in_window(t, home) != fac.in_window(t, gh) or (m in (13, 3))
    assert fac.in_window(CYCLE0 + 17 * 60, gh) and fac.in_window(CYCLE0 + 2 * 60, gh)
    assert not fac.in_window(CYCLE0 + 840 - 10, home)                       # sát cuối khung: không gửi nữa
    assert fac.next_window_start(CYCLE0 + 300, home) == CYCLE0 + 1200 + 240
    assert fac.next_window_start(CYCLE0 + 100, home) == CYCLE0 + 240
    assert fac.next_window_start(CYCLE0 + 100, gh) == CYCLE0 + 840
    assert fac.in_window(123, None)


def test_outside_window_sends_nothing_and_waits_for_own_window():
    sent = []
    rec, out, _ = fac.run_step({}, KEY, ADDR, CYCLE0 + 300, _get(), _post([], sent), window=fac.claim_window("14-4"))
    assert out == "window-wait" and sent == [] and rec["next_ts"] == CYCLE0 + 840


def test_burst_stops_before_window_closes_then_next_window(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    sent, slept = [], []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    t0 = CYCLE0 + 22 * 60                                   # phút 22 của khung 14-4 (hết ở phút 24 = 1440 s)
    w = fac.claim_window("14-4")
    rec, out, _ = fac.run_step({}, KEY, ADDR, t0, _get(), _post([busy] * 15, sent), sleep=slept.append,
                               log=lambda m: None, window=w)
    # chỉ gửi khi còn > SEND_MARGIN trước khi hết khung (1440 s)
    n = next(k for k in range(16) if not fac.in_window(t0 + k * fac.BUSY_PAUSE_SEC, w))   # lần đầu ra khỏi khung
    assert 1 < n < 15
    assert out == "busy-edge-keep-nonce:503" and len(sent) == n and len(slept) == n - 1
    assert rec["next_ts"] == CYCLE0 + 1200 + 840             # đầu khung kế tiếp của làn này


def test_30_tries_fill_the_actions_window_without_entering_the_home_window(monkeypatch):
    # làn Actions bắt đầu ~phút 12:45 của chu kỳ 20 phút, mỗi lần gửi ~22 giây kể cả chờ trả lời: 15 lần hết ở phút ~18
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    w, home = fac.claim_window("11-1"), fac.claim_window("1-11")
    t, at = [CYCLE0 + 12 * 60 + 45], []

    def send(url, body):
        at.append(t[0])
        t[0] += 2
        return 503, {"reason": "faucet_busy", "queue": "busy", "retryAfterSeconds": 28}, None

    rec, out, _ = fac.run_step({}, KEY, ADDR, t[0], _get(), send, sleep=lambda x: t.__setitem__(0, t[0] + x),
                               log=lambda m: None, window=w, clock=lambda: t[0])
    assert out == "busy-edge-keep-nonce:503" and 18 <= len(at) < 30
    assert all(fac.in_window(x, w) and not fac.in_window(x, home) for x in at) and at[-1] - at[0] > 7 * 60


def test_nonce_reused_signs_above_faucet_floor_instead_of_6h(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    floor = int(NOW * 1000) + 5_000_000
    sent = []
    r409 = (409, {"reason": "nonce_reused", "error": f"Nonce already used; sign a nonce greater than {floor}"}, None)
    ok = (200, {"success": True, "amount": 115, "txHash": "0xbeef"}, None)
    rec, out, alert = fac.run_step({"nonce": str(int(NOW * 1000) - 1000)}, KEY, ADDR, NOW, _get(),
                                   _post([r409, ok], sent), sleep=lambda s: None, log=lambda m: None)
    assert out == "claimed" and len(sent) == 2 and int(sent[1][1]["nonce"]) == floor + 1 and "115" in alert


def test_nonce_reused_single_try_retries_in_a_minute_not_6h(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_BUSY_TRIES", raising=False)
    r409 = (409, {"reason": "nonce_reused", "error": "sign a nonce greater than 1797141900000"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([r409], []))
    assert out == "nonce-reused-new-nonce:409" and rec["next_ts"] == int(NOW) + 60
    assert rec["nonce"] is None and rec["nonce_floor"] == 1797141900000


# --- 31/12: làn GitHub cũng chạy xong hết phiên mới xin ---------------------------------------------------------------

def test_the_lane_claims_only_after_the_wallet_is_spent():
    sent, wallet, ok = [], [12.2, 0], (200, {"success": True, "amount": "24", "txHash": "0x1", "tier": "agent"}, None)

    def go(rec, at):
        return fac.run_step(rec, KEY, ADDR, at, _get(), _post([ok], sent), wallet_fn=lambda a, t: tuple(wallet))
    rec, out, alert = go({}, NOW)
    assert out.startswith("wait-sessions") and "12.20" in out and not sent and alert is None
    assert rec["next_ts"] == int(NOW) + fac.SPEND_RETRY and rec["spending"] == [int(NOW), 12.2]
    wallet[:] = [0.9, 2]
    rec, out, _ = go(rec, NOW + 600)
    assert out.startswith("wait-sessions") and not sent
    assert rec["next_ts"] == int(NOW) + 600 + fac.HOLD_RETRY      # ví cạn: xem lại sớm, không lỡ khung xin (01/01 07:58Z)
    wallet[:] = [0.9, 0]
    rec, out, _ = go(rec, NOW + 3600)
    assert out == "claimed" and len(sent) == 1 and "spending" not in rec


def test_an_unreadable_explorer_does_not_hold_an_empty_wallet_for_hours():
    """01/01 17:57Z: phiên dồn ví xong, không lượt nào đang mua, explorer lỗi 503 -> làn GitHub định chờ tới 150 phút."""
    ok = (200, {"success": True, "amount": "159", "txHash": "0x1", "tier": "agent"}, None)

    def go(wallet, after):
        sent, rec = [], {"spending": [int(NOW), 1.8]}
        _, out, _ = fac.run_step(rec, KEY, ADDR, NOW + after, _get(), _post([ok], sent), wallet_fn=lambda a, t: wallet)
        return out.split(":")[0], len(sent)
    assert go((1.8, None), fac.SETTLE_GRACE - 60) == ("wait-sessions", 0)      # phiên có thể đang chốt
    assert go((1.8, None), fac.SETTLE_GRACE) == ("claimed", 1)
    for wallet in ((1.8, 1), (None, None), (43.9, None)):                      # còn phiên / không biết số dư / ví còn tiền: như cũ
        assert go(wallet, fac.SETTLE_GRACE) == ("wait-sessions", 0)


@pytest.mark.parametrize("wallet", [(None, None), (2.0, None), (2.0, 0)])
def test_the_lane_still_claims_when_the_wallet_is_empty_or_unreadable(wallet):
    ok = (200, {"success": True, "amount": "10", "txHash": "0x1"}, None)
    assert fac.run_step({}, KEY, ADDR, NOW, _get(), _post([ok], []), wallet_fn=lambda a, t: wallet)[1] == "claimed"


@pytest.mark.parametrize("rows,buying,want", [
    ([], False, 0), ([], True, 1), (None, False, None), (None, True, 1),
    ([{"status": "open", "openedAt": (NOW - 60) * 1000}] * 2, True, 2), ([{"status": "open", "openedAt": 0}], False, 0),
    ([{"status": "open", "openedAt": (NOW - 60) * 1000}], False, 0)])          # không mua mà kênh còn mở = phiên hỏng
def test_claim_wallet_state(monkeypatch, rows, buying, want):
    ac = _claim_env(monkeypatch, 1.25)

    class R:
        def raise_for_status(self):
            if rows is None:
                raise RuntimeError("503")

        def json(self):
            return {"data": rows}
    monkeypatch.setattr(ac, "_explorer_get", lambda *a, **k: R())
    assert ac._claim_wallet_state(ADDR, NOW, buying) == (1.25, want)
    monkeypatch.setattr(ac, "direct_rpc_free_balance", lambda call, addr: (_ for _ in ()).throw(ValueError("rpc")))
    assert ac._claim_wallet_state(ADDR, NOW, buying) == (None, want)


# --- 22/12: faucet bận ~5 phút không được giữ chân bước mở phiên khi ví đã đủ FLOP ------------------------------

def _claim_env(monkeypatch, have):
    from decimal import Decimal

    import agent_cron as ac
    for k, v in {"FLOP_FAUCET_AGENT_CLAIM": "on", "FLOP_DIRECT_ENABLED": "on", "FLOP_DIRECT_NETWORK": "testnet",
                 "FLOP_DIRECT_MAX_FLOP": "1.25", "FLOP_DIRECT_PARALLEL": "2", "FLOP_DIRECT_REFUND_RESERVE": "1.9",
                 "FLOP_DIRECT_RPC_URL": "https://rpc.example", "FLOP_WALLET_USE_DID": "on"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ac, "direct_rpc_free_balance", lambda call, addr: None if have is None else Decimal(str(have)))
    return ac


def test_a_busy_faucet_does_not_hold_up_sessions_when_the_wallet_has_enough(monkeypatch):
    import threading
    ac, go, ran = _claim_env(monkeypatch, 50), threading.Event(), []
    monkeypatch.setattr(ac, "testnet_claim_step", lambda st, k: (go.wait(5), ran.append(threading.current_thread().name)))
    t = ac.testnet_claim_start({}, KEY)
    assert t is not None and ran == []                       # trả về ngay, faucet còn đang chờ
    go.set()
    t.join(5)
    assert ran == ["faucet-claim"]


@pytest.mark.parametrize("have", [None, 0.3, 5.39])
def test_a_low_or_unknown_balance_still_claims_first(monkeypatch, have):
    ac, ran = _claim_env(monkeypatch, have), []
    monkeypatch.setattr(ac, "testnet_claim_step", lambda st, k: ran.append(1))
    assert ac.testnet_claim_start({}, KEY) is None and ran == [1]


def test_no_balance_read_when_the_claim_is_not_due_or_off(monkeypatch):
    ac, asked = _claim_env(monkeypatch, 50), []
    monkeypatch.setattr(ac, "_claim_can_wait", lambda k: asked.append(1) or True)
    assert ac.testnet_claim_start({fac.KEY: {"next_ts": 9_999_999_999}}, KEY) is None and asked == []
    monkeypatch.setenv("FLOP_FAUCET_AGENT_CLAIM", "off")
    assert ac.testnet_claim_start({}, KEY) is None and asked == []


def test_state_writes_from_two_threads_do_not_lose_keys(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    import agent_cron as ac
    monkeypatch.setattr(ac, "STATE_FILE", str(tmp_path / "state.json"))
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda i: ac.save_state({f"k{i}": i}), range(60)))
    assert ac.load_state() == {f"k{i}": i for i in range(60)}


def test_main_waits_for_the_claim_before_saving_to_kv():
    import inspect

    import agent_cron as ac
    src = inspect.getsource(ac.main)
    assert src.index("testnet_claim_start(") < src.index("direct_session_step(") < src.index("_claim_thread.join()") \
        < src.index("persist_durable_to_kv(")


# --- 28/12: phiên mua dài giữ lượt agent 1-2 giờ -> luồng phụ xin faucet tiếp trong lúc đó ----------------------

def _watch(monkeypatch, step, state=None, poll=0.01, error=0.01, first=None):
    import agent_cron as ac
    monkeypatch.setenv("FLOP_FAUCET_AGENT_CLAIM", "on")
    monkeypatch.setattr(ac, "CLAIM_WATCH_POLL", poll)
    monkeypatch.setattr(ac, "CLAIM_WATCH_ERROR", error)
    monkeypatch.setattr(ac, "testnet_claim_step", step)
    return ac.testnet_claim_watch({} if state is None else state, KEY, first)


def _until(cond, sec=5):
    import time
    end = time.time() + sec
    while not cond() and time.time() < end:
        time.sleep(0.005)
    assert cond()


def test_the_faucet_is_asked_again_while_a_long_session_runs(monkeypatch):
    import time
    state, ran = {}, []

    def step(st, k, stop=None):
        ran.append(stop)
        st[fac.KEY] = {"next_ts": time.time() + (0.05 if len(ran) < 3 else 9999)}
        return "busy-edge-keep-nonce:503"
    stop, t = _watch(monkeypatch, step, state)
    _until(lambda: len(ran) == 3)
    time.sleep(0.1)
    assert len(ran) == 3 and ran[0] is stop            # chưa tới giờ hẹn thì không gửi
    stop.set()
    t.join(5)
    assert not t.is_alive()


def test_the_watch_never_overlaps_the_first_burst_and_stops_at_once(monkeypatch):
    import threading
    import time
    go, ran = threading.Event(), []
    first = threading.Thread(target=go.wait, args=(5,))
    first.start()
    stop, t = _watch(monkeypatch, lambda st, k, stop=None: ran.append(1) or stop.wait(5), first=first)
    time.sleep(0.1)
    assert ran == []                                   # đợt đầu lượt còn chạy
    go.set()
    _until(lambda: ran == [1])
    stop.set()
    t.join(2)
    assert not t.is_alive() and ran == [1]


def test_the_watch_rests_after_an_error_and_is_off_with_the_lane(monkeypatch):
    import time

    import agent_cron as ac
    ran = []
    stop, t = _watch(monkeypatch, lambda st, k, stop=None: ran.append(1) or "error", error=60)
    _until(lambda: ran == [1])
    time.sleep(0.1)
    stop.set()
    t.join(2)
    assert ran == [1] and not t.is_alive()
    monkeypatch.setenv("FLOP_FAUCET_AGENT_CLAIM", "off")
    assert ac.testnet_claim_watch({}, KEY) is None


@pytest.mark.parametrize("when", ["nap", "post"])
def test_a_halted_burst_sends_nothing_more_and_resumes_soon(monkeypatch, when):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "off")
    sent, off, naps = [], [], []

    def post(url, body):
        sent.append(body["nonce"])
        if when == "post" and len(sent) == 2:
            off.append(1)
        return 503, {"reason": "faucet_busy", "queue": "busy"}, {}

    def nap(s):
        naps.append(s)
        if when == "nap" and len(naps) == 2:
            off.append(1)
    rec, out, alert = fac.run_step({}, KEY, ADDR, NOW, _get(), post, sleep=nap, log=lambda *a: None, halt=lambda: bool(off))
    assert out == "busy-edge-keep-nonce:503" and alert is None and len(sent) == 2
    assert int(NOW) < rec["next_ts"] <= int(NOW) + sum(naps) + fac.HALT_RETRY    # không chờ tới khung sau


def test_a_halt_while_the_faucet_is_closed_sends_nothing(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    shut = {"faucet": {**LIMITS["faucet"], "agent": {**LIMITS["faucet"]["agent"], "queue": {"accepting": False}}}}
    off, sent = [], []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(limits=shut), _post([], sent), sleep=lambda s: off.append(1),
                               log=lambda *a: None, halt=lambda: bool(off))
    assert out == "queue-closed" and sent == [] and rec["next_ts"] <= int(NOW) + 60


def test_a_claim_taken_in_when_the_session_ends_keeps_its_nonce(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    off = []

    def post(url, body):
        off.append(1)
        raise TimeoutError("held")
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), post, sleep=lambda s: None, log=lambda *a: None, halt=lambda: bool(off))
    assert out == "error-post:TimeoutError" and rec["nonce"] == rec["maybe_in"] == str(int(NOW * 1000))


def test_the_watch_runs_only_around_the_buying_step():
    import inspect

    import agent_cron as ac
    src = inspect.getsource(ac.main)
    a, b, c, d, e = (src.index(x) for x in ("testnet_claim_watch(", "direct_session_step(", "_claim_watch[0].set()",
                                            "_claim_watch[1].join()", "persist_durable_to_kv("))
    assert a < b < c < d < e and "finally:" in src[b:c]


# --- 502 khi hỏi biên nhận: hỏng thật (faucet nói transfer_failed) hay chưa rõ (SDK chính thức phân biệt, 23/12) ---

def _poll_once(rec, answer, now=NOW, sent=None, post=(), logs=None, **kw):
    return fac.run_step(rec, KEY, ADDR, now, _get(ACHAIN), _post(list(post), [] if sent is None else sent),
                        http_get_receipt=_rcpt([answer], []), log=(logs if logs is not None else []).append, **kw)


def test_502_without_a_reason_keeps_the_receipt_and_the_nonce():
    for data in (None, {}, {"error": "Bad gateway"}, {"reason": "indexer_unavailable"}):
        logs, nonce = [], str(int(NOW * 1000) - 60000)
        rec, out, alert = _poll_once({"nonce": nonce, "receipt": "rcpt-SECRET"}, (502, data, None), logs=logs)
        assert out == "async-poll-retry:502" and alert is None
        assert rec["receipt"] == "rcpt-SECRET" and rec["nonce"] == nonce
        named = bool((data or {}).get("reason"))                              # faucet nói lý do khác: đường cũ, hẹn 300 giây
        assert rec["next_ts"] == int(NOW) + (300 if named else fac.ASYNC_POLL_MIN) and any("502" in m for m in logs)


def test_transfer_failed_is_final_wherever_the_faucet_puts_it():
    for st, data in ((502, {"status": "failed", "reason": "transfer_failed"}), (503, {"reason": "transfer_failed"}),
                     (200, {"status": "transfer_failed"}), (502, {"reason": "transfer_preparation_failed"})):
        logs = []
        rec, out, _ = _poll_once({"nonce": str(int(NOW * 1000) - 60000), "receipt": "r"}, (st, data, None), logs=logs)
        why = fac.failure_reason(data)
        assert out == f"refused:{st}:{why}" and rec["nonce"] is None and "receipt" not in rec
        assert rec["next_ts"] == int(NOW) + 900 and any(why in m for m in logs)


def test_unclear_receipt_is_dropped_after_a_limit_and_the_same_nonce_is_resent():
    nonce, sent = str(int(NOW * 1000) - 60000), []
    rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (503, None, None))
    rec, out, _ = _poll_once(rec, (503, None, None), now=NOW + fac.UNCLEAR_MAX - 1, sent=sent)
    assert out == "async-poll-retry:503" and sent == []
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    rec, out, _ = _poll_once(rec, (503, None, None), now=NOW + fac.UNCLEAR_MAX + 299, sent=sent, post=[ok])
    assert out == "claimed" and sent[0][1]["nonce"] == nonce and "receipt" not in rec and "unclear_ts" not in rec


def test_a_repeated_502_signs_a_new_nonce_once_the_wallet_shows_no_grant():
    nonce, sent, logs = str(int(NOW * 1000) - 60000), [], []
    acc = (202, {"status": "pending", "receipt": "new"}, None)
    rec, out, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), sent=sent, grants_fn=lambda a: [])
    assert out == "async-poll-retry:502" and sent == [] and rec["nonce"] == nonce
    rec, out, _ = _poll_once(rec, (502, None, None), now=NOW + 300, sent=sent, post=[acc], logs=logs, grants_fn=lambda a: [])
    assert out == "async-accepted" and len(sent) == 1 and int(sent[0][1]["nonce"]) > int(nonce)
    assert rec["receipt"] == "new" and "unclear_ts" not in rec and any("ký nonce mới" in m for m in logs)


def test_a_repeated_502_with_the_money_in_the_wallet_is_not_claimed_again():
    nonce, sent = str(int(NOW * 1000) - 60000), []
    rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), grants_fn=lambda a: [])
    rec, out, _ = _poll_once(rec, (502, None, None), now=NOW + 300, sent=sent, grants_fn=lambda a: [_batch(NOW + 90)])
    assert out == "claimed-onchain" and sent == [] and rec["nonce"] is None and "receipt" not in rec


def test_a_repeated_502_waits_longer_while_the_wallet_cannot_be_read():
    def boom(a):
        raise RuntimeError("explorer down")
    for bad in (boom, lambda a: None, None):
        nonce, sent = str(int(NOW * 1000) - 60000), []
        rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), grants_fn=bad)
        rec, out, _ = _poll_once(rec, (502, None, None), now=NOW + fac.UNCLEAR_MAX - 1, sent=sent, grants_fn=bad)
        assert out == "async-poll-retry:502" and sent == [] and rec["nonce"] == nonce
        ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
        rec, out, _ = _poll_once(rec, (502, None, None), now=NOW + fac.UNCLEAR_MAX + 299, sent=sent, post=[ok], grants_fn=bad)
        assert out == "claimed" and int(sent[0][1]["nonce"]) > int(nonce)


def test_a_repeated_502_respects_the_window_and_the_spend_check():
    w, t0 = fac.claim_window("11-1"), 1_797_984_000 + 58 * 60               # phút 18; lượt sau ở phút 3 = khung máy nhà
    st = {"nonce": str((t0 - 60) * 1000), "receipt": "r"}
    rec, _, _ = _poll_once(st, (502, None, None), now=t0, grants_fn=lambda a: [], window=w)
    sent = []
    rec2, out, _ = _poll_once(rec, (502, None, None), now=t0 + 300, sent=sent, grants_fn=lambda a: [], window=w)
    assert out == "window-wait" and sent == [] and rec2["nonce"] is None and "receipt" not in rec2
    old = [_batch(t0 - 3600)]                                                # máy nhà nhận 1 giờ trước, chưa chi đủ
    rec3, out, _ = _poll_once(rec, (502, None, None), now=t0 + 300, sent=sent, grants_fn=lambda a: old, spend_fn=lambda a, t: 0.1)
    assert out == "wait-spend:0.100" and sent == [] and rec3["nonce"] is None


def test_a_clear_answer_restarts_the_unclear_clock():
    nonce = str(int(NOW * 1000) - 60000)
    rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None))
    rec, _, _ = _poll_once(rec, (202, {"status": "pending"}, None), now=NOW + 600)
    rec, out, _ = _poll_once(rec, (502, None, None), now=NOW + fac.UNCLEAR_MAX + 60)
    assert out == "async-poll-retry:502" and rec["receipt"] == "r"
    acc = (202, {"status": "pending", "receipt": "new"}, None)                # biên nhận mới: đồng hồ cũ không tính
    rec, out, _ = fac.run_step({"unclear_ts": 1}, KEY, ADDR, NOW, _get(ACHAIN), _post([acc], []),
                               http_get_receipt=_rcpt([], []))
    assert out == "async-accepted" and "unclear_ts" not in rec


def test_resent_nonce_answered_transfer_failed_is_final():
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([(502, {"reason": "transfer_failed"}, None)], []))
    assert out == "refused:502:transfer_failed" and rec["nonce"] is None and rec["next_ts"] == int(NOW) + 900


def test_answer_note_hides_the_receipt_and_stays_on_one_line():
    note = fac.answer_note({"reason": "x", "error": "receipt rcpt-SECRET\nnot found " + "y" * 300}, "rcpt-SECRET")
    assert "SECRET" not in note and "\n" not in note and len(note) <= 120
    assert fac.answer_note(None) == fac.answer_note({}) == "không kèm lý do"


# --- Nhịp gửi khi bận: chờ đúng số giây faucet hẹn, tối thiểu 20 (chủ ví 23/12) ---

def _busy(wait_body=None, header=None, queue="busy"):
    body = {"reason": "faucet_busy", "queue": queue}
    if wait_body is not None:
        body["retryAfterSeconds"] = wait_body
    return (503, body, {"Retry-After": header} if header is not None else None)


def test_busy_pause_is_never_shorter_than_the_faucet_asks():
    assert [fac.busy_pause(w)[0] for w in (None, 0, 1, 20, 21, 36, 60, 90)] == [20, 20, 20, 20, 20, 20, 20, 90]
    assert "hẹn 1s" in fac.busy_pause(1)[1] and "không hẹn" in fac.busy_pause(None)[1]


def test_burst_waits_what_the_faucet_asks(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    slept, logs, sent = [], [], []
    ans = [_busy(28), _busy(header="33"), _busy(1), _busy(), _busy(queue="full", wait_body=75),
           (503, {"reason": "indexer_unavailable", "retryAfterSeconds": 40}, None),
           (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)]
    _, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post(ans, sent), sleep=slept.append, log=logs.append)
    assert out == "claimed" and slept == [20, 20, 20, 20, 75, 20] and len(sent) == 7
    assert "chờ 20s (faucet hẹn 28s)" in logs[0] and "không hẹn" in logs[3]


def test_long_wait_ends_the_burst_and_is_honoured_next_time(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "15")
    slept, sent = [], []
    rec, _, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([_busy(30), _busy(3000)], sent),
                             sleep=slept.append, log=lambda m: None)
    assert slept == [20] and len(sent) == 2 and rec["next_ts"] == int(NOW) + 3020
    w, t0 = fac.claim_window("14-4"), 1_797_984_000 + 14 * 60                # 14 phút sau đầu chu kỳ: khung còn 10 phút
    slept, sent = [], []
    rec, _, _ = fac.run_step({}, KEY, ADDR, t0, _get(), _post([_busy(240)] * 15, sent), window=w,
                             sleep=slept.append, log=lambda m: None)
    assert slept == [240] * (len(sent) - 1) and 1 < len(sent) < 4 and rec["next_ts"] >= t0 + sum(slept) + 240


# --- Canh lúc faucet mở rồi mới gửi (chủ ví 23/12) ---

def _lim(accepting=True, indexer=True, held=False, status="open"):
    agent = dict(LIMITS["faucet"]["agent"], queue={"waiting": 9, "capacity": 2800, "accepting": accepting})
    return {"faucet": {"status": status, "agent": agent}, "claimService": {"indexerReady": indexer}, "signingHeld": held}


def _get_seq(lims):
    """/limits trả lần lượt từng phần tử (phần tử cuối lặp lại); phần tử là Exception thì ném ra."""
    seq = list(lims)

    def g(url):
        if url.endswith("/chain"):
            return 200, CHAIN
        x = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(x, Exception):
            raise x
        return x if isinstance(x, tuple) else (200, x)
    return g


def test_closed_reason_matches_the_faucet_page():
    assert fac.closed_reason(_lim()) == ""
    assert "hàng đợi" in fac.closed_reason(_lim(accepting=False)) and "khối" in fac.closed_reason(_lim(indexer=False))
    assert "ký" in fac.closed_reason(_lim(held=True)) and "low_balance" in fac.closed_reason(_lim(status="low_balance"))
    for unknown in (None, [], {}, {"faucet": None}, LIMITS, {"faucet": {"agent": {"queue": "x"}}, "claimService": 1}):
        assert fac.closed_reason(unknown) == ""                     # thiếu dữ liệu: cứ gửi như cũ


def test_burst_waits_for_the_queue_to_open_before_every_send(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "20")
    shut, op = _lim(accepting=False), _lim()
    slept, sent, logs = [], [], []
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get_seq([op, shut, shut, op, shut, _lim(held=True), op]),
                               _post([_busy(31), (200, {"success": True, "txHash": "0x1", "amount": "10"}, None)], sent),
                               sleep=slept.append, log=logs.append)
    assert out == "claimed" and len(sent) == 2 and slept == [10, 10, 20, 10, 10]
    assert sent[0][1]["nonce"] == sent[1][1]["nonce"] and "[1/20]" in "".join(logs)   # lần hỏi không tính là lần gửi
    assert sum("đang đóng" in m for m in logs) == 3 and sum("mở lại" in m for m in logs) == 2


def test_closed_for_the_whole_window_sends_nothing_and_keeps_the_nonce(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "20")
    w, t0 = fac.claim_window("14-4"), 1_797_984_000 + 17 * 60
    for old in (None, str((t0 - 1200) * 1000)):
        slept, sent = [], []
        rec, out, alert = fac.run_step({"nonce": old} if old else {}, KEY, ADDR, t0, _get_seq([_lim(accepting=False)]),
                                       _post([], sent), window=w, sleep=slept.append, log=lambda m: None)
        assert out == "queue-closed" and sent == [] and alert is None and rec.get("nonce") == old
        assert rec["next_ts"] == t0 - 3 * 60 + 1200 and fac.in_window(t0 + sum(slept), w)
    slept = []                                                     # không khung: không chờ quá một đợt
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get_seq([_lim(accepting=False)]), _post([], []), sleep=slept.append,
                               log=lambda m: None)
    assert out == "queue-closed" and sum(slept) < fac.BUSY_BURST_WAIT and rec["next_ts"] == int(NOW) + fac.BUSY_BURST_WAIT


def test_unreadable_limits_do_not_block_sending(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "20")
    for bad in (OSError("x"), (503, None), (429, None)):
        sent = []
        _, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get_seq([_lim(), bad]), sleep=lambda s: 1 / 0, log=lambda m: None,
                                 http_post=_post([(200, {"success": True, "txHash": "0x1"}, None)], sent))
        assert out == "claimed" and len(sent) == 1


def test_single_send_mode_does_not_watch_the_queue(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_BUSY_TRIES", raising=False)
    calls, sent = [], []
    fac.run_step({}, KEY, ADDR, NOW, _get(limits=_lim(accepting=False), calls=calls), _post([_busy(30)], sent), sleep=lambda s: 1 / 0)
    assert len(sent) == 1 and sum(u.endswith("/limits") for u in calls) == 1


# ---- 24/12: chưa chi đủ từ lần nhận trước -> không gửi ---------------------------------------------------------------
def test_an_unspent_grant_is_not_claimed_again_until_enough_is_paid():
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)
    sent, calls, since, st = [], [], [], {"last_ok_ts": NOW - 2000}
    rec, out, alert = fac.run_step(st, KEY, ADDR, NOW, _get(calls=calls), _post([ok], sent), grants_fn=lambda a: [],
                                   spend_fn=lambda a, t: since.append(t) or 0.2)
    assert out == "wait-spend:0.200" and alert is None and sent == [] and calls == [] and since == [NOW - 2000]
    assert rec["next_ts"] == int(NOW) + fac.SPEND_RETRY and not rec.get("nonce")
    rec, out, _ = fac.run_step(rec, KEY, ADDR, NOW + 400, _get(), _post([ok], sent), grants_fn=lambda a: [],
                               spend_fn=lambda a, t: fac.REFILL_MIN_SPEND)
    assert out == "claimed" and len(sent) == 1


def test_a_grant_taken_by_the_home_lane_counts_as_the_last_grant():
    since = []
    out = fac.run_step({"last_ok_ts": NOW - 9000}, KEY, ADDR, NOW, _get(), _post([], []),
                       grants_fn=lambda a: [_batch(int(NOW) - 600)], spend_fn=lambda a, t: since.append(t) or 0.0)[1]
    assert out == "wait-spend:0.000" and since == [int(NOW) - 600]


def test_the_spend_check_never_blocks_when_unsure():
    ok = (200, {"success": True, "amount": 10, "txHash": "0x1"}, None)

    def boom(*a):
        raise OSError("503")
    for rec, grants, spend in (({"last_ok_ts": NOW - 2000}, lambda a: [], boom),                 # explorer lỗi
                               ({"last_ok_ts": NOW - 2000}, boom, lambda a, t: None),
                               ({}, lambda a: [], lambda a, t: 0.0),                             # chưa từng nhận
                               ({"last_ok_ts": NOW - fac.DAY - 5}, lambda a: [], lambda a, t: 0.0),
                               ({"last_ok_ts": NOW - 2000, "nonce": str(int(NOW - 60) * 1000)}, lambda a: [],
                                lambda a, t: 0.0)):                                              # yêu cầu dở dang
        sent = []
        assert fac.run_step(rec, KEY, ADDR, NOW, _get(), _post([ok], sent), grants_fn=grants, spend_fn=spend)[1] == "claimed"
        assert len(sent) == 1


def test_the_agent_passes_its_paid_channels_to_the_spend_check(monkeypatch):
    import agent_cron as ac

    class R:
        def raise_for_status(self): pass
        def json(self): return {"data": [{"paymentStatus": "PAID", "updatedAt": NOW * 1000, "escrow": str(10**18)},
                                         {"paymentStatus": "LOCKED", "updatedAt": NOW * 1000, "escrow": str(10**18)}]}
    monkeypatch.setattr(ac, "_explorer_get", lambda *a, **k: R())
    assert abs(ac._claim_paid_since(ADDR, NOW - 5) - 0.85) < 1e-9 and ac._claim_paid_since(ADDR, NOW + 5) == 0.0
    monkeypatch.setenv("FLOP_FAUCET_AGENT_CLAIM", "on")
    seen = {}
    monkeypatch.setattr(fac, "run_step", lambda *a, **k: seen.update(k) or ({}, "wait", None))
    monkeypatch.setattr("flop_gateway.wallet_key", lambda k: KEY)
    ac.testnet_claim_step({}, KEY)
    assert seen["spend_fn"] is ac._claim_paid_since


# --- gửi đồng bộ (FLOP_FAUCET_SYNC, 26/12) -------------------------------------------------------------------------


def _sync(monkeypatch, responses, rec=None, now=NOW, grants=None, sent=None):
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "5")
    sent = [] if sent is None else sent
    out = fac.run_step(rec or {}, KEY, ADDR, now, _get(ACHAIN), _post(responses, sent), http_get_receipt=_rcpt([], []),
                       grants_fn=grants, sleep=lambda s: None, log=lambda m: None)
    return out, sent


def test_sync_claim_omits_async_and_takes_the_direct_answer(monkeypatch):
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
    ok = (200, {"success": True, "txHash": "0xabc", "amount": 10}, None)
    (rec, out, alert), sent = _sync(monkeypatch, [busy, ok])
    assert out == "claimed" and rec["claims"][-1]["tx"] == "0xabc" and "10 FLOP" in alert
    assert len(sent) == 2 and all("async" not in b for _, b in sent) and sent[0][1]["nonce"] == sent[1][1]["nonce"]


def test_sync_502_without_reason_stops_then_signs_a_new_nonce_only_when_wallet_is_unpaid(monkeypatch):
    bad = (502, None, None)
    (rec, out, _), sent = _sync(monkeypatch, [bad])
    old = rec["nonce"]
    assert out == "sync-502" and len(sent) == 1 and old == sent[0][1]["nonce"]
    assert rec["next_ts"] == int(NOW) + fac.RENEW_AFTER

    def unread(addr):
        raise RuntimeError("explorer")
    (r1, _, _), s1 = _sync(monkeypatch, [bad], rec=rec, now=NOW + 300, grants=unread)
    assert s1[0][1]["nonce"] == old and r1["nonce"] == old                       # không đọc được ví: giữ nonce
    (r2, _, _), s2 = _sync(monkeypatch, [bad], rec=rec, now=NOW + 300, grants=lambda a: [])
    assert int(s2[0][1]["nonce"]) > int(old) and r2["sync_502"][0] == s2[0][1]["nonce"]


def test_sync_timeout_then_edge_busy_signs_a_new_nonce_next_burst_when_the_wallet_is_unpaid(monkeypatch):
    # 26/12: nonce hết giờ chờ bị giữ 3 giờ, làn kia dùng nonce cao hơn -> lúc lọt cửa nhận 409.
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "2")
    edge = (503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "20"})

    def go(rec, now, answers, grants):
        seen, it = [], iter(answers)

        def post(url, body):
            seen.append(body["nonce"])
            a = next(it)
            if a is None:
                raise TimeoutError("read")
            return a
        return fac.run_step(dict(rec), KEY, ADDR, now, _get(ACHAIN), post, http_get_receipt=_rcpt([], []),
                            sleep=lambda s: None, grants_fn=grants)[0], seen

    def unread(addr):
        raise RuntimeError("explorer")
    rec, s0 = go({}, NOW, [None, edge], lambda a: [])
    assert s0[0] == s0[1] == rec["nonce"]
    ok = (200, {"success": True, "txHash": "0xabc", "amount": 10}, {})
    for now, grants, fresh in ((NOW + 1200, lambda a: [], True), (NOW + 120, lambda a: [], False),
                               (NOW + 400, unread, False), (NOW + 700, unread, True)):       # không đọc được ví: đợi 10 phút
        _, s1 = go({**rec, "next_ts": 0}, now, [ok], grants)
        assert (int(s1[0]) > int(s0[0])) is fresh and (s1[0] == s0[0]) is not fresh


def _held_burst(monkeypatch, grants, held=(1,), tries=30):
    """Đợt đồng bộ: lần gửi `held` bị faucet giữ tới hết giờ chờ, còn lại báo bận. Trả (rec, outcome, [(giây, nonce)], log)."""
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", str(tries))
    t, seen, logs = [0], [], []

    def nap(s):
        t[0] += s

    def post(url, body):
        seen.append((t[0], body["nonce"]))
        if len(seen) in held:
            t[0] += 100
            raise TimeoutError("read")
        return 503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "20"}
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(ACHAIN), post, http_get_receipt=_rcpt([], []), sleep=nap,
                               log=logs.append, clock=lambda: NOW + t[0], grants_fn=lambda a: grants(t[0]))
    return rec, out, seen, logs


def test_a_held_claim_that_paid_nothing_is_replaced_after_five_minutes_inside_the_burst(monkeypatch):
    rec, out, seen, logs = _held_burst(monkeypatch, lambda t: [])
    first = seen[0][1]
    old, new = [s for s, n in seen if n == first], [s for s, n in seen if n != first]
    assert max(old) < 100 + fac.TIMEOUT_RENEW <= min(new) <= 100 + fac.TIMEOUT_RENEW + 20   # tính từ lúc hết giờ chờ
    assert len({n for _, n in seen}) == 2 and int(rec["nonce"] or rec["last_nonce"]) > int(first)
    assert sum("ví chưa có tiền — ký nonce mới" in m for m in logs) == 1


def test_a_held_claim_keeps_its_nonce_in_the_burst_while_the_wallet_cannot_be_read(monkeypatch):
    calls = []

    def unread(t):
        calls.append(t)
        raise RuntimeError("explorer")
    _, _, seen, _ = _held_burst(monkeypatch, unread)
    assert len({n for _, n in seen}) == 1
    assert calls and all(b - a >= fac.RENEW_AFTER for a, b in zip(calls, calls[1:]))         # không hỏi explorer dồn dập


def test_an_unreadable_wallet_only_delays_the_new_nonce_by_five_minutes():
    s = ["7", 1000]
    for age, read, due in ((59, True, False), (60, True, True), (60, False, False), (359, False, False), (360, False, True)):
        assert fac.renew_due(s, "7", 1000 + age, read) is due
    assert not fac.renew_due(s, "8", 9e9, True) and not fac.renew_due(None, "7", 9e9, True)


def test_a_held_claim_that_was_paid_ends_the_burst_without_a_new_claim(monkeypatch):
    def paid(t):
        return [_batch(NOW + 150)] if t >= 150 else []
    rec, out, seen, _ = _held_burst(monkeypatch, paid)
    assert out == "claimed-onchain" and len({n for _, n in seen}) == 1
    assert rec["nonce"] is None and rec["claims"][-1]["tier"] == "onchain" and "sync_502" not in rec


def test_sync_timeout_repeats_the_same_nonce(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "5")
    seen = []

    def post(url, body):
        seen.append(body["nonce"])
        if len(seen) == 1:
            raise TimeoutError("read")
        return 200, {"success": True, "txHash": "0xabc", "amount": 10}, {}
    _, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(ACHAIN), post, http_get_receipt=_rcpt([], []),
                             sleep=lambda s: None, log=lambda m: None)
    assert out == "claimed" and seen[0] == seen[1]


def test_sync_is_off_by_default_and_only_it_extends_the_post_timeout(monkeypatch):
    import agent_cron
    got = []

    class R:
        content, status_code, headers = b"", 200, {}
    monkeypatch.setattr(agent_cron.requests, "post", lambda *a, **k: got.append(k["timeout"]) or R())
    monkeypatch.delenv("FLOP_FAUCET_SYNC", raising=False)
    assert fac.sync_claims() is False
    agent_cron._claim_http_post("u", {"nonce": "1"})
    monkeypatch.setenv("FLOP_FAUCET_SYNC", "on")
    agent_cron._claim_http_post("u", {"nonce": "1"})
    agent_cron._claim_http_post("u", {"nonce": "1", "async": True})
    assert got == [30, fac.SYNC_POST_TIMEOUT, 30]


# --- giữ đơn qua 502 (FLOP_FAUCET_KEEP_CLAIM, 27/12) -------------------------------------------------------------------

def test_keep_claim_resends_the_same_nonce_through_502_then_gives_up_after_four_hours(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    nonce, sent, logs = str(int(NOW * 1000) - 60000), [], []
    edge = (503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "28"})
    rec, t = {"nonce": nonce, "receipt": "r", "last_nonce": nonce, "maybe_in": nonce}, NOW
    while t < NOW + fac.HOLD_502_SEC:
        rec, out, _ = _poll_once({**rec, "next_ts": 0}, (502, None, None), now=t, sent=sent, post=[edge], logs=logs, grants_fn=lambda a: [])
        assert out.startswith("busy-edge-keep-nonce") and rec["nonce"] == nonce and rec["receipt"] == "r"
        assert rec["next_ts"] <= t + 120                                          # hỏi lại ngay lượt sau, không đợi đợt kế
        t += 300
    assert len(sent) == fac.HOLD_502_SEC // 300 == 48 and {b["nonce"] for _, b in sent} == {nonce}
    acc = (202, {"status": "pending", "receipt": "new"}, None)
    rec, out, _ = _poll_once({**rec, "next_ts": 0}, (502, None, None), now=t, sent=sent, post=[acc], logs=logs, grants_fn=lambda a: [])
    assert out == "async-accepted" and int(sent[-1][1]["nonce"]) > int(nonce) and rec["receipt"] == "new" and "bare502" not in rec
    assert any("bỏ đơn cũ" in m for m in logs)


def test_keep_claim_keeps_waiting_while_the_wallet_cannot_be_read_and_outside_its_window(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    nonce = str(int(NOW * 1000) - 60000)
    old = {"nonce": nonce, "receipt": "r", "bare502": [int(NOW) - 9000, 50]}
    edge, sent = (503, {"reason": "faucet_busy", "queue": "busy"}, None), []
    rec, out, _ = _poll_once(dict(old), (502, None, None), sent=sent, post=[edge], grants_fn=lambda a: None)
    assert rec["nonce"] == nonce and rec["receipt"] == "r" and len(sent) == 1
    w = fac.claim_window("11-1")
    t0 = 1_797_984_000 + 3 * 60                                                 # phút 3: khung của máy nhà
    rec, out, _ = _poll_once({"nonce": str((t0 - 60) * 1000), "receipt": "r"}, (502, None, None), now=t0, grants_fn=lambda a: [], window=w)
    assert out == "window-wait" and rec["receipt"] == "r" and rec["next_ts"] == t0 + 300


def test_keep_claim_final_answers_drop_the_receipt_with_the_nonce(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    nonce = str(int(NOW * 1000) - 60000)
    for ans in ((409, {"reason": "nonce_reused", "error": "greater than 5"}, None), (403, {"reason": "agent_spend_missing"}, None)):
        rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), post=[ans], grants_fn=lambda a: [])
        assert rec["nonce"] is None and "receipt" not in rec and "bare502" not in rec
    rec, out, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), post=[(429, None, None)], grants_fn=lambda a: [])
    assert out == "rate-limited-keep-claim:429" and rec["nonce"] == nonce and rec["receipt"] == "r"


def test_keep_claim_is_off_by_default(monkeypatch):
    monkeypatch.delenv("FLOP_FAUCET_KEEP_CLAIM", raising=False)
    assert fac.keep_claim() is False


def test_keep_claim_gives_up_a_claim_that_is_too_old_even_without_a_502(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    for age, kept in ((fac.KEEP_NONCE_AGE - 60, True), (fac.KEEP_NONCE_AGE + 60, False)):
        nonce, sent = str(int((NOW - age) * 1000)), []
        edge = (503, {"reason": "faucet_busy", "queue": "busy"}, None)
        rec, _, _ = _poll_once({"nonce": nonce, "receipt": "r"}, (502, None, None), sent=sent, post=[edge], grants_fn=lambda a: [])
        assert (rec["nonce"] == nonce and rec.get("receipt") == "r") is kept and len(sent) == 1


# --- hai làn dùng chung một đơn (28/12) --------------------------------------------------------------------------------
SLOT0 = int(NOW) - (int(NOW) - fac.SLOT_OFFSET) % fac.SLOT_SEC          # khung chữ ký gần nhất trước NOW


def test_shared_nonce_is_the_same_whenever_either_lane_asks():
    grant = SLOT0 - 5000
    want = fac.shared_nonce(grant + 1400, grant)
    assert int(want) % 1000 == 0 and (int(want) // 1000 - fac.SLOT_OFFSET) % fac.SLOT_SEC == 0
    assert grant + 120 < int(want) // 1000 <= grant + 130 + fac.SLOT_SEC                # khoản cũ không bị nhầm là tiền của đơn mới
    assert {fac.shared_nonce(grant + s, grant) for s in range(1400, fac.SHARED_BLOCK, 977)} == {want}
    assert int(fac.shared_nonce(int(want) // 1000 + fac.SHARED_BLOCK, grant)) == int(want) + fac.SHARED_BLOCK * 1000
    assert fac.shared_nonce(grant + 60, grant) is None                                   # chưa tới khung đầu tiên sau lần nhận
    # số đó đã bỏ: khung thấp nhất cao hơn mốc; mốc cao hơn mọi khung đã tới -> không có
    assert int(fac.shared_nonce(NOW, grant, int(want))) == int(fac.shared_nonce(NOW, grant, int(want) + 7)) == int(want) + fac.SLOT_SEC * 1000
    assert fac.shared_nonce(NOW, grant, SLOT0 * 1000) is None
    assert int(fac.shared_nonce(NOW, 0)) <= NOW * 1000 and int(fac.shared_nonce(NOW, NOW + 999)) <= NOW * 1000


def test_shared_adopt_only_takes_a_newer_signature_slot():
    ok = SLOT0 * 1000
    assert fac.shared_adopt(ok - 1200000, ok, NOW)
    for theirs in (ok - 1200000, ok - 2400000, ok + 1, ok + 60000, ok + 1200000 * 9, 0, None, "x"):
        assert not fac.shared_adopt(ok - 1200000, theirs, NOW)


def test_keep_claim_takes_over_the_home_lane_claim_on_409(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "5")
    mine, theirs, sent = str((SLOT0 - 1200) * 1000), str(SLOT0 * 1000), []
    r409 = (409, {"reason": "nonce_reused", "error": f"sign a nonce greater than {theirs}"}, None)
    rec, out, _ = _poll_once({"nonce": mine, "receipt": "r"}, (502, None, None), sent=sent, sleep=lambda s: None,
                             post=[r409, (202, {"status": "pending", "receipt": "new"}, None)], grants_fn=lambda a: [])
    assert out == "async-accepted" and [b["nonce"] for _, b in sent] == [mine, theirs] and rec["receipt"] == "new"
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "1")
    rec, _, _ = _poll_once({"nonce": mine, "receipt": "r"}, (502, None, None), post=[r409], grants_fn=lambda a: [])
    assert rec["nonce"] == theirs and "receipt" not in rec                               # hết lượt gửi: lượt sau gửi đơn chung


def test_keep_claim_keeps_the_shared_nonce_when_only_the_edge_was_busy(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    edge, sent, rec = (503, {"reason": "faucet_busy", "queue": "busy"}, None), [], {}
    for k in range(4):
        rec, out, _ = fac.run_step({**rec, "next_ts": 0}, KEY, ADDR, NOW + k * 1200, _get(), _post([edge], sent), grants_fn=lambda a: [])
    assert len(sent) == 4 and {b["nonce"] for _, b in sent} == {fac.shared_nonce(NOW, 0)}


def test_keep_claim_waits_for_the_next_slot_when_no_shared_nonce_is_ready(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    for old in ({"last_ok_ts": int(NOW) - 60}, {"nonce_floor": SLOT0 * 1000 + 7}):       # vừa nhận tiền / mốc faucet cao hơn
        sent = []
        rec, out, _ = fac.run_step(dict(old), KEY, ADDR, NOW, _get(), _post([], sent), grants_fn=lambda a: [])
        assert out == "wait-slot" and sent == [] and rec["next_ts"] == SLOT0 + fac.SLOT_SEC and not rec.get("nonce")


def test_keep_claim_can_still_try_the_wrapped_signature(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_KEEP_CLAIM", "on")
    sent, bad = [], (401, {"reason": "claim_signature_invalid"}, None)
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([bad, (200, {"success": True, "amount": 10}, None)], sent),
                               grants_fn=lambda a: [])
    assert out == "claimed" and len(sent) == 2 and rec["variant"] == "wrapped"


@pytest.mark.parametrize("after,naps", [([True], ["S"]), ([False, True], ["S", 10])])
def test_a_faucet_that_just_opened_is_given_a_moment_before_the_claim(after, naps, monkeypatch):
    monkeypatch.setattr(fac, "OPEN_SETTLE_SEC", 35)                 # 31/12: tắt (0), test giữ lại để bật lại được
    """30/12 (#4585): đơn vào ngay lúc mở hết hạn trước đợt trả. Đóng lại trong lúc chờ: lần mở kế gửi ngay, không chờ nữa."""
    seq, slept, logs = [False, True, *after], [], []
    got = fac.wait_open(lambda: (200, _lim(accepting=seq.pop(0))), slept.append, lambda s: True, logs.append)
    assert got == "" and seq == [] and slept == [10] + [fac.OPEN_SETTLE_SEC if x == "S" else x for x in naps]


def test_no_wait_when_already_open_or_when_the_window_is_nearly_over(monkeypatch):
    monkeypatch.setattr(fac, "OPEN_SETTLE_SEC", 35)
    slept = []
    assert fac.wait_open(lambda: (200, _lim()), slept.append, lambda s: True, lambda m: None) == "" and slept == []
    seq = [False, True]
    assert fac.wait_open(lambda: (200, _lim(accepting=seq.pop(0))), slept.append, lambda s: s <= 10, lambda m: None) == "" and slept == [10]


def test_back_to_the_29_12_pace():
    """31/12 (chủ ví): về lại cách 29/12 — gửi ngay khi faucet mở, 20 giây một lần, hẹn quá 60 giây mới chờ đủ."""
    assert fac.OPEN_SETTLE_SEC == 0 and fac.BUSY_PAUSE_SEC == 20 and fac.BUSY_HONOR_OVER == 60
    seq, slept = [False, True], []
    assert fac.wait_open(lambda: (200, _lim(accepting=seq.pop(0))), slept.append, lambda s: True, lambda m: None) == "" and slept == [10]


def _pool_empty(wait=30, reason="daily_cap"):
    return (429, {"success": False, "reason": reason}, {"Retry-After": str(wait)})


def test_an_empty_shared_pool_does_not_end_the_burst(monkeypatch):
    # 01/01 11:36Z: lọt cửa nhưng quỹ chung hết -> bỏ luôn 4 phút cuối khung. Quỹ nhả dần nên chờ đúng giờ hẹn rồi gửi tiếp.
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    sent, naps = [], []
    paid = (200, {"success": True, "amount": "42", "txHash": "0xabc"}, {})
    rec, out, _ = fac.run_step({}, KEY, ADDR, CYCLE0 + 700, _get(), _post([_pool_empty(), _pool_empty(), paid], sent),
                               window=fac.claim_window("11-1"), sleep=naps.append, log=lambda *a: None)
    assert out == "claimed" and len(sent) == 3 and rec["claims"][-1]["amount"] == 42
    assert naps == [30, 30] and len({b["nonce"] for _, b in sent}) == 3      # kết quả cuối: mỗi lần một số mới


def test_an_empty_pool_at_the_end_of_the_window_waits_for_the_next_one(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    sent, at = [], CYCLE0 + 1200                                  # còn 60 giây là hết khung 11-1
    rec, out, _ = fac.run_step({}, KEY, ADDR, at, _get(), _post([_pool_empty(40)], sent),
                               window=fac.claim_window("11-1"), sleep=lambda s: None, log=lambda *a: None)
    assert out == "refused:429:daily_cap" and len(sent) == 1 and rec["next_ts"] >= at + 40
    assert fac.in_window(rec["next_ts"], fac.claim_window("11-1"))


def test_the_wallets_own_daily_cap_still_stops_the_burst(monkeypatch):
    monkeypatch.setenv("FLOP_FAUCET_BUSY_TRIES", "30")
    sent = []
    busy = (503, {"reason": "faucet_busy", "queue": "busy"}, {"Retry-After": "25"})
    rec, out, _ = fac.run_step({}, KEY, ADDR, CYCLE0 + 700, _get(), _post([busy, _pool_empty(900, "agent_daily_cap")], sent),
                               window=fac.claim_window("11-1"), sleep=lambda s: None, log=lambda *a: None)
    assert out == "refused:429:agent_daily_cap" and len(sent) == 2
    assert rec["next_ts"] == int(CYCLE0 + 700) + 20 + 900         # tính từ lúc bị từ chối, sau 20 giây đã chờ


def test_after_a_grant_a_quick_session_is_claimed_within_minutes_but_never_before_it_ends():
    paid = (200, {"success": True, "amount": "20", "txHash": "0xabc"}, {})
    rec, out, _ = fac.run_step({}, KEY, ADDR, NOW, _get(), _post([paid], []))
    assert out == "claimed"
    soon = NOW + 480                                              # phiên dồn ví xong sau 8 phút
    sent = []
    _, out, _ = fac.run_step(rec, KEY, ADDR, soon, _get(), _post([], sent), spend_fn=lambda a, t: 18.0, wallet_fn=lambda a, n: (1.9, 1))
    assert out.startswith("wait-sessions") and not sent           # phiên chưa xong: chưa xin
    _, out, _ = fac.run_step(rec, KEY, ADDR, soon, _get(), _post([], sent), spend_fn=lambda a, t: 0.0, wallet_fn=lambda a, n: (1.9, 0))
    assert out.startswith("wait-spend") and not sent              # chưa thấy phiên được trả: chưa xin
    _, out, _ = fac.run_step(rec, KEY, ADDR, soon, _get(), _post([paid], sent), spend_fn=lambda a, t: 18.0, wallet_fn=lambda a, n: (1.9, 0))
    assert out == "claimed" and len(sent) == 1
