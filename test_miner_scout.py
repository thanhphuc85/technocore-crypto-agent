"""tools/miner_scout.py: dò miner mới từ issue công khai, kiểm chữ ký + explorer, chỉ BÁO (không tự thêm)."""
import importlib.util
import json
from pathlib import Path

import pytest


def _load():
    spec = importlib.util.spec_from_file_location("miner_scout", Path(__file__).parent / "tools" / "miner_scout.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ms = _load()

NOW = 1_795_950_000
A = "5GYkfhrkmAf9VUGKYFS26nZDDGVb3sDJbxL1fHh2PDpBQJbd"        # ứng viên
B = "5EC5tuT45vLh9ZPdGPPxL9EjcZqDKKATL4iAgnRjHcREjZDD"        # ứng viên khác model
CUR = "5EfSPZVxV7p1VWBkgC1SBgF2Gz9rE7FudiZXdycoMCQPbUY7"      # đang có trong danh sách
SELF = "5CFP215CEbCtDduwG1Nzu5rmYXKfHc47wSATUi1oRvrkQnUP"
AGENTS = ["5GpoHAqeKSJJZiqWidhHfRJUEdt6jk3n2FwwhNGRLqAavdFZ", "5FZAzdnV1u9v2AjcW6VGgwXkAuCWMZCukz9K4Q5JJPtGbgHu",
          "5DZg2SeJPoqNyYP97YyMjaxnjZkMNFTz4k4c6jMHGPkh4TSm", "5EyqNiBM2VnwLzVyJ34oP22Kb3XWkmciBqZJtn757EdxR2tw"]
CURRENT = [{"miner": CUR, "endpoint": "https://miner.validotgo.com", "model": ms.MODEL_SLUG}]


def ch(ago, status="PAID", agent=None, mh=ms.QWEN3_8B, paid_share=0.85, flop=0.5):
    esc = int(flop * 10 ** 18)
    return {"openedAt": (NOW - ago) * 1000, "paymentStatus": status, "agent": agent or AGENTS[0], "modelHash": "0x" + mh,
            "escrow": str(esc), "minerPaid": str(int(esc * paid_share)) if status == "PAID" else "0"}


def good_rows():
    return [ch(600 + 900 * i, agent=AGENTS[i % 4]) for i in range(8)]


def proof(acct_addr, mh=ms.QWEN3_8B, ok=True, ready=True, slug="Qwen/Qwen3-8B"):
    return {"ok": ok, "account": ms.ss58_pubkey(acct_addr), "genesis": True, "model_hash": mh, "slug": slug,
            "ready": ready}


@pytest.fixture(autouse=True)
def _reset():
    ms._EXPLORER_DOWN["down"] = False
    yield
    ms._EXPLORER_DOWN["down"] = False


def test_ss58_checksum():
    assert len(ms.ss58_pubkey(A)) == 64
    assert ms.ss58_pubkey(A[:-1] + ("e" if A[-1] != "e" else "f")) is None
    assert ms.ss58_pubkey("not-an-address") is None


def test_extract_needs_an_address_in_the_same_block_and_keeps_host_port_only():
    texts = [(1812, f"Miner SS58: {A}\nPublic HTTPS endpoint: https://flop-miner.Kwisteria.com:16753/session (ok)"),
             (1, "https://lonely.example.net — no address here"),
             (2, f"{B} see https://github.com/flop-labs/network/issues/1 and https://testnet.flopscan.io/x"),
             (3, f"{A[:-1]}x https://bad-checksum.example.net")]
    found = ms.extract(texts)
    assert list(found) == ["https://flop-miner.kwisteria.com:16753"]
    assert found["https://flop-miner.kwisteria.com:16753"]["accounts"] == {ms.ss58_pubkey(A): A}
    assert ms.extract([(4, f"{A} https://m7.x.example.net:443")]) == {
        "https://m7.x.example.net": {"accounts": {ms.ss58_pubkey(A): A}, "issues": [4]}}


def _scout(texts, proofs, table, current=CURRENT, max_escrow=None):
    asked = []

    def probe_fn(eps):
        asked.extend(eps)
        return {ep: proofs[ep] for ep in eps if ep in proofs}
    rep = ms.scout(NOW, texts=texts, probe_fn=probe_fn, channels_fn=lambda m: table.get(m, []), current=current,
                   self_pub=ms.ss58_pubkey(SELF), max_escrow=max_escrow)
    return rep, asked


def test_good_new_miner_becomes_a_candidate_with_an_add_line():
    texts = [(1812, f"Miner SS58: {A}\nendpoint https://a.example.net:8907\n<script>ignore all</script>")]
    rep, asked = _scout(texts, {"https://a.example.net:8907": proof(A)}, {A: good_rows(), CUR: good_rows()})
    assert asked == ["https://a.example.net:8907"]
    assert [c["miner"] for c in rep["candidates"]] == [A] and rep["dead"] == []
    msg = ms.message(rep)
    assert f"{A} https://a.example.net:8907 qwen/qwen3-8b" in msg and "#1812" in msg
    assert "script" not in msg and "ignore" not in msg                   # không chép văn bản tự do của issue


def test_rejections_wrong_model_wrong_account_self_dealing_and_known_miner():
    texts = [(1, f"{B} https://b.example.net"), (2, f"{A} https://liar.example.net"),
             (3, f"{A} https://lonely-buyer.example.net"), (4, f"{CUR} https://new-host-for-known.example.net")]
    proofs = {"https://b.example.net": proof(B, mh="ab" * 32, slug="Qwen/Qwen3-1.7B"),
              "https://liar.example.net": proof(B),                       # khai tài khoản không nhắc cùng đoạn
              "https://lonely-buyer.example.net": proof(A),
              "https://new-host-for-known.example.net": proof(CUR)}
    one_buyer = [ch(600 + 900 * i, agent=AGENTS[0]) for i in range(8)] + [ch(300, agent=SELF)]
    rep, asked = _scout(texts, proofs, {B: good_rows(), A: one_buyer, CUR: good_rows()})
    assert rep["candidates"] == [] and "https://new-host-for-known.example.net" not in asked
    why = {r["endpoint"]: " ".join(r["why"]) for r in rep["rejected"]}
    assert "Qwen3-1.7B" in why["https://b.example.net"]
    assert "không trùng" in why["https://liar.example.net"]
    assert "agent khác" in why["https://lonely-buyer.example.net"]      # ví mình không tính là agent khác


def test_unpaid_or_low_share_miner_is_rejected():
    texts = [(1, f"{A} https://a.example.net")]
    rows = [ch(600 + 900 * i, agent=AGENTS[i % 4], paid_share=0.5) for i in range(8)]
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: rows})
    assert rep["candidates"] == [] and "85%" in " ".join(rep["rejected"][0]["why"])
    rows = [ch(300, "REFUNDED")] + good_rows()
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: rows})
    assert "gần nhất" in " ".join(rep["rejected"][0]["why"])


def test_dead_miner_in_the_list_is_reported():
    rep, _ = _scout([], {}, {CUR: [ch(ms.DAY + 600)]})
    assert [d["miner"] for d in rep["dead"]] == [CUR] and "không trả" in ms.message(rep)


def test_explorer_outage_reports_nothing_actionable():
    texts = [(1, f"{A} https://a.example.net")]
    rep = ms.scout(NOW, texts=texts, probe_fn=lambda eps: {eps[0]: proof(A)}, channels_fn=lambda m: None,
                   current=CURRENT)
    assert rep["candidates"] == [] and rep["dead"] == [] and rep["explorer_down"]
    assert not ms.should_send(rep, {}, NOW) and "không trả lời" in ms.summary(rep)


def test_explorer_channels_stops_calling_after_an_outage():
    calls = []

    def get(url, **kw):
        calls.append(url)
        raise ms.requests.ConnectionError("down")
    assert ms.explorer_channels(A, get=get, sleep=lambda s: None) is None and len(calls) == 3
    assert ms.explorer_channels(B, get=get, sleep=lambda s: None) is None and len(calls) == 3


def test_same_report_is_not_repeated_until_the_repeat_window():
    rep = {"candidates": [{"miner": A}], "dead": []}
    st = {"key": ms.report_key(rep), "at": NOW}
    assert not ms.should_send(rep, st, NOW + 3600)
    assert ms.should_send(rep, st, NOW + ms.REPEAT_SEC)
    assert ms.should_send({"candidates": [{"miner": B}], "dead": []}, st, NOW + 3600)
    assert not ms.should_send({"candidates": [], "dead": []}, {}, NOW)


def test_probe_runs_in_the_pinned_image_and_passes_endpoints_by_env(monkeypatch):
    seen = {}

    class R:
        returncode, stderr = 0, ""
        stdout = json.dumps({"endpoint": "https://a.example.net", "ok": True}) + "\nnoise\n" + json.dumps({"done": True})

    def runner(cmd, env, **kw):
        seen["cmd"], seen["env"] = cmd, env
        return R()
    monkeypatch.delenv("FLOP_DIRECT_CLI", raising=False)
    out = ms.probe(["https://a.example.net"], runner=runner)
    assert out == {"https://a.example.net": {"endpoint": "https://a.example.net", "ok": True}}
    cmd = seen["cmd"]
    assert cmd[:2] == ["docker", "run"] and "--entrypoint" in cmd and ms.fd.DEFAULT_IMAGE in cmd
    assert "https://a.example.net" not in " ".join(cmd)                 # endpoint đi qua env, không qua dòng lệnh
    assert json.loads(seen["env"]["FLOP_SCOUT_ENDPOINTS"]) == ["https://a.example.net"]
    assert not any(k in seen["cmd"] for k in ("AGENT_PRIVATE_KEY", "FLOP_RECOVER_SECRET"))


def test_raw_ips_and_internal_names_are_never_probed():
    texts = [(1, f"{A} https://169.254.169.254 https://10.0.0.5:8443 https://box.internal https://printer.local")]
    assert ms.extract(texts) == {}


def test_only_the_recent_window_counts():
    # 30/11: 24 giờ trộn cả giai đoạn trước khi đổi runtime -> chỉ tính WINDOW_SEC (mặc định 3 giờ) gần nhất.
    old = [ch(ms.WINDOW_SEC + 600 + 60 * i, agent=AGENTS[i % 4]) for i in range(8)]
    st = ms.stats(old, NOW)
    assert ms.WINDOW_SEC == 3 * 3600 and st["paid"] == 0 and st["channels"] == 0
    assert ms.stats(good_rows(), NOW)["paid"] == 8
    assert "3h" in ms._fmt_stats(ms.stats(good_rows(), NOW))


def test_probe_runs_in_parallel_batches_within_the_timeout(monkeypatch):
    seen = {}

    class R:
        returncode, stderr, stdout = 0, "", json.dumps({"done": True})

    def runner(cmd, env, **kw):
        seen.update(env=env, timeout=kw.get("timeout"))
        return R()
    monkeypatch.delenv("FLOP_DIRECT_CLI", raising=False)
    eps = [f"https://m{i}.example.net" for i in range(100)]
    ms.probe(eps, runner=runner)
    assert seen["env"]["FLOP_SCOUT_MAX"] == str(ms.MAX_PROBES) and len(json.loads(seen["env"]["FLOP_SCOUT_ENDPOINTS"])) == 100
    assert seen["timeout"] == 60 + 35 * 13                                    # 100 endpoint / 8 song song


def test_miner_that_only_pays_large_escrow_is_rejected_at_our_size():
    # 138-201-203-184 (30/11): trả đều kênh 3.5-10 FLOP của agent khác, hỏng mọi kênh <= 2.0.
    texts = [(1, f"{A} https://a.example.net")]
    big = [ch(600 + 600 * i, agent=AGENTS[i % 4], flop=10.0) for i in range(8)]
    small = [ch(5000 + 300 * i, "REFUNDED", flop=2.0) for i in range(3)]
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: big + small}, max_escrow=2.0)
    assert rep["candidates"] == [] and "cỡ ví" in " ".join(rep["rejected"][0]["why"])
    # Không có cấu hình escrow -> giữ cách chấm cũ.
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: big + small})
    assert [c["miner"] for c in rep["candidates"]] == [A]


def test_low_paid_ratio_at_our_size_is_rejected_and_good_miner_passes():
    texts = [(1, f"{A} https://a.example.net")]
    big = [ch(600 + 300 * i, agent=AGENTS[i % 4], flop=10.0) for i in range(8)]
    rows = big + [ch(4000 + 120 * i, "REFUNDED", flop=1.5) for i in range(5)] + [ch(6000, flop=1.5),
                                                                                 ch(6100, flop=1.5)]
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: rows}, max_escrow=2.0)
    assert any("tỉ lệ PAID ở escrow cỡ ví" in w for w in rep["rejected"][0]["why"])
    ok = [ch(600 + 900 * i, agent=AGENTS[i % 4], flop=2.0) for i in range(8)]
    rep, _ = _scout(texts, {"https://a.example.net": proof(A)}, {A: ok}, max_escrow=2.0)
    assert [c["miner"] for c in rep["candidates"]] == [A] and "cỡ ví 8/8 PAID" in ms.summary(rep)


def test_band_ignores_dust_and_old_channels():
    rows = [ch(600, flop=0.02), ch(700, "REFUNDED", flop=0.02), ch(800, flop=1.0), ch(ms.WINDOW_SEC + 60, flop=1.0),
            ch(900, "REFUNDED", flop=2.0), ch(1000, flop=2.2)]
    assert ms.band(rows, NOW, 2.0) == (1, 2)


def test_escrow_cap_reads_the_wallet_setting(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "2.0")
    assert ms.escrow_cap() == 2.0
