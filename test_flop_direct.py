"""Test flop_direct — mua compute TRỰC TIẾP từ một miner (kênh đứng tên ví agent).

CLI chính thức và explorer được giả (runner/fetch_channel tiêm vào): không Docker, không Node, không mạng."""
import json
import os
import re
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import agent_cron as ac
import flop_direct as fd
import flop_gateway as fg
import token_manager as tm

NOW = 1_800_000_000
KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
ADDR = fg.wallet_address(KEY)
MINER = fg.ss58_encode(bytes([7]) * 32)
OTHER = fg.ss58_encode(bytes([9]) * 32)
CH = "0x" + "ab" * 32
CH2 = "0x" + "cd" * 32
MH = "0x" + "11" * 32
MH2 = "0x" + "22" * 32


def offer(miner=MINER, min_escrow=5 * 10 ** 16, model_hash=MH, forward=None, max_turns=1):
    """Một dòng /api/session-offers đúng định dạng SDK đọc ({"offer": {...}, "minerSignature": ...})."""
    o = {"miner": miner, "modelHash": model_hash, "precision": 0, "enclaveKey": "0x" + "00" * 32,
         "minEscrow": str(min_escrow), "maxTurns": max_turns, "maxDuration": "600", "expiry": "99999999",
         "nonce": "1"}
    if forward:
        o["forward"] = forward
    return {"offer": o, "minerSignature": "0x" + "ee" * 64}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("FLOP_DIRECT") or k.startswith("FLOP_WALLET"):
            monkeypatch.delenv(k)
    for k, v in {"FLOP_DIRECT_ENABLED": "on", "FLOP_DIRECT_MINER": MINER,
                 "FLOP_DIRECT_ENDPOINT": "https://miner.example", "FLOP_DIRECT_MODEL": "qwen/qwen2.5-0.5b-instruct",
                 "FLOP_WALLET_USE_DID": "on", "TESTNET_ENABLED": "true", "FLOP_DIRECT_MAX_PER_RUN": "1",
                 "FLOP_DIRECT_MAX_TOKENS": "8", "FLOP_DIRECT_PACE": "off", "FLOP_DIRECT_FEE_WATCH_SEC": "0",
                 "TOKEN_LEDGER_FILE": str(tmp_path / "ledger.json")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ac, "STATE_FILE", str(tmp_path / "state.json"))


class CLI:
    """CLI giả: `keys import` trả địa chỉ (mặc định đúng ví agent), `session run` theo kịch bản."""

    def __init__(self, session=None, address=ADDR):
        self.calls, self.address = [], address
        self.session = session or (0, json.dumps({"ok": True, "reply": "OK", "channel": CH, "settle_tx": "0x01",
                                                  "completion_tokens": "2"}), "")

    def __call__(self, cmd, env, timeout):
        self.calls.append({"cmd": list(cmd), "env": dict(env), "timeout": timeout})
        if "keys" in cmd and "import" in cmd:
            ks = cmd[cmd.index("--out") + 1]
            return 0, json.dumps({"ok": True, "address": self.address, "keystore": ks, "type": "ed25519"}), ""
        return self.session

    def sessions(self):
        return [c for c in self.calls if "session" in c["cmd"]]


def paid(agent=ADDR, miner_paid=20 * 10 ** 15, burned=10 ** 15, head="finalized"):
    return {"agent": agent, "status": "settled", "paymentStatus": "PAID", "minerPaid": str(miner_paid),
            "burned": str(burned), "observationHead": head}


def mst(state, miner=MINER):
    """Trạng thái riêng của một miner trong state[flop_direct]."""
    return state[fd.KEY]["miners"][fd._mkey(miner)]


def step(state, cli, explorer=None, book=True, network="testnet", **kw):
    explorer = explorer if explorer is not None else {}
    alerts = kw.pop("alerts", [])

    def book_fn(amount, channel, model, escrow=None):
        return tm.record_direct_spend(amount, f"inference-session direct {model}", channel, escrow=escrow)

    offers = kw.pop("offers", [offer()])
    offers_fn = kw.pop("offers_fn", lambda miner, mh: offers)
    return fd.run_step(state, agent_key=KEY, now=kw.pop("now", NOW), prompt=kw.pop("prompt", "What is 2+2?"),
                       network=network, fetch_channel=lambda cid: explorer.get(cid),
                       book_fn=book_fn if book else None, runner=cli, alert=alerts.append,
                       log=kw.pop("log", lambda m: None), offers_fn=offers_fn, **kw)


# --- cấu hình & chốt chặn -------------------------------------------------------------------

def test_off_by_default_makes_no_calls(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_ENABLED")
    cli = CLI()
    assert step({}, cli)["outcome"] == "off" and cli.calls == []


@pytest.mark.parametrize("var,val,why", [
    ("FLOP_DIRECT_MINER", "", "thiếu FLOP_DIRECT_MINER"),
    ("FLOP_DIRECT_MINER", "5notanaddress", "không phải địa chỉ SS58"),
    ("FLOP_DIRECT_ENDPOINT", "http://miner.example", "https://"),
    ("FLOP_DIRECT_MODEL", "qwen; rm -rf /", "ký tự lạ"),
    ("FLOP_DIRECT_MAX_FLOP", "999", "<= 200"),
    ("FLOP_DIRECT_MAX_FLOP", "-1", "số dương"),
    ("FLOP_DIRECT_VIA", "force", "FLOP_DIRECT_ALLOW_FORCE=on"),
    ("FLOP_DIRECT_VIA", "auto", "FLOP_DIRECT_ALLOW_FORCE=on"),
])
def test_bad_configuration_opens_nothing(monkeypatch, var, val, why):
    monkeypatch.setenv(var, val)
    cli = CLI()
    r = step({}, cli)
    assert r["outcome"] == "unconfigured" and why in r["reason"] and cli.calls == []


def test_force_needs_the_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_VIA", "force")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    cli = CLI()
    assert step({}, cli)["outcome"] == "opened"
    assert cli.sessions()[0]["cmd"][-1] == "force"


def test_force_passes_a_channel_lifetime_the_cli_outlives(monkeypatch):
    # CLI 0.10.x mặc định kênh 1200 s, dài hơn ngân sách bước direct: đường force luôn truyền --max-duration (mặc định 600)
    # và CLI được chờ quá thời hạn đó + biên, không thì bị giết trước khi SDK kịp thu hồi escrow của kênh hỏng.
    monkeypatch.setenv("FLOP_DIRECT_VIA", "force")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    cli = CLI()
    assert step({}, cli)["outcome"] == "opened"
    run = cli.sessions()[0]
    assert run["cmd"][run["cmd"].index("--max-duration") + 1] == str(fd.DEFAULT_FORCE_MAX_DURATION_SEC)
    assert run["timeout"] >= fd.DEFAULT_FORCE_MAX_DURATION_SEC + fd.MAXDUR_MARGIN_SEC
    monkeypatch.setenv("FLOP_DIRECT_MAX_DURATION_SEC", "900")
    cli = CLI()
    step({}, cli)
    assert cli.sessions()[0]["cmd"][cli.sessions()[0]["cmd"].index("--max-duration") + 1] == "900"
    monkeypatch.setenv("FLOP_DIRECT_MAX_DURATION_SEC", "60")
    assert any("FLOP_DIRECT_MAX_DURATION_SEC" in e for e in fd.config()[1])


def test_buying_from_the_agents_own_wallet_is_refused(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MINER", fg.ss58_encode(fg._raw_pub(KEY), prefix=0))   # cùng ví, prefix khác
    cli = CLI()
    assert step({}, cli)["outcome"] == "refused" and cli.calls == []


def test_denied_miner_is_refused(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_DENY_MINERS", f"{OTHER},{MINER}")
    cli = CLI()
    assert step({}, cli)["outcome"] == "refused" and cli.calls == []
    monkeypatch.delenv("FLOP_DIRECT_DENY_MINERS")
    assert step({}, cli, deny=[MINER])["outcome"] == "refused" and cli.calls == []


# --- khoá: chỉ qua biến môi trường, keystore tạm, đúng địa chỉ ------------------------------------

def test_secret_is_never_on_the_command_line_and_only_reaches_the_import():
    cli = CLI()
    step({}, cli)
    seed_hex = fg._raw_priv(fg.wallet_key(KEY)).hex()
    for c in cli.calls:
        assert all(seed_hex not in a for a in c["cmd"])
    imp, run = cli.calls
    assert imp["env"][fd.SECRET_ENV] == "0x" + seed_hex
    assert fd.SECRET_ENV not in run["env"] and fd.PASSWORD_ENV in run["env"]
    assert imp["env"][fd.PASSWORD_ENV] == run["env"][fd.PASSWORD_ENV] and len(run["env"][fd.PASSWORD_ENV]) >= 32


def test_docker_command_pins_the_image_digest_and_passes_env_by_name_only():
    cli = CLI()
    step({}, cli)
    imp, run = cli.calls
    assert imp["cmd"][:2] == ["docker", "run"] and fd.DEFAULT_IMAGE in imp["cmd"] and "@sha256:" in fd.DEFAULT_IMAGE
    assert ["-e", fd.SECRET_ENV] == imp["cmd"][imp["cmd"].index(fd.SECRET_ENV) - 1:imp["cmd"].index(fd.SECRET_ENV) + 1]
    assert fd.SECRET_ENV not in run["cmd"]
    flop_args = run["cmd"][run["cmd"].index(fd.DEFAULT_IMAGE) + 1:]       # sau image = tham số của CLI
    assert flop_args[flop_args.index("--keystore") + 1] == "/work/keystore.json"
    assert flop_args[flop_args.index("--network") + 1] == "testnet"
    assert flop_args[flop_args.index("--via") + 1] == "offer"


def test_temporary_keystore_folder_is_removed(monkeypatch):
    made = []
    real = fd.tempfile.mkdtemp
    monkeypatch.setattr(fd.tempfile, "mkdtemp", lambda **k: made.append(real(**k)) or made[-1])
    step({}, CLI())
    assert made and not os.path.exists(made[0])


def test_keystore_for_another_address_stops_everything():
    cli, alerts = CLI(address=OTHER), []
    st = {}
    r = step(st, cli, alerts=alerts)
    assert r["outcome"] == "refused" and cli.sessions() == [] and alerts
    assert st[fd.KEY]["wait_until"] == NOW + fd.UNSUPPORTED_BACKOFF_SEC       # dừng CHUNG, mọi miner


def test_local_cli_mode(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_CLI", "node /opt/flop/cli.js")
    cli = CLI()
    step({}, cli)
    run = cli.sessions()[0]["cmd"]
    assert run[:2] == ["node", "/opt/flop/cli.js"] and run[run.index("--keystore") + 1].endswith("keystore.json")


# --- ghi sổ theo explorer -----------------------------------------------------------------

def test_happy_path_books_only_after_the_explorer_shows_paid():
    st, cli = {}, CLI()
    r = step(st, cli)
    assert r["outcome"] == "opened" and st[fd.KEY]["pending"][0]["channel"] == CH
    assert tm.load_ledger().get("session_cumulative") is None              # chưa ghi: explorer chưa có
    nxt = CLI(session=(0, json.dumps({"ok": True, "channel": CH2, "settle_tx": "0x02"}), ""))
    r = step(st, nxt, explorer={CH: paid()}, now=NOW + 300)
    assert r["booked"] == 1 and r["booked_flop"] == pytest.approx(0.021)
    led = tm.load_ledger()
    assert led["session_cumulative"]["FLOP"] == "0.021" and led["unlock"]["spent_testnet"]["FLOP"] == "0.021"
    assert led["direct_attributed"]["FLOP"] == "0.021" and led["gateway_epoch_done"]["FLOP"] == "0.021"
    assert [p["channel"] for p in st[fd.KEY]["pending"]] == [CH2]          # kênh cũ xong -> mở kênh mới


def test_direct_spend_does_not_confirm_pending_gateway_spend():
    """Chi trực tiếp nằm trong tổng on-chain của ví nhưng đã có trong sổ -> không được dùng để xác nhận
    nhầm khoản gateway đang chờ (đứng tên broker)."""
    tm.credit("100")
    tm.record_gateway_spend("5", "inference-session gateway m", "gw-1")
    st = {}
    step(st, CLI())
    step(st, CLI(), explorer={CH: paid(miner_paid=3 * 10 ** 18, burned=0)}, now=NOW + 300)
    tm.confirm_gateway_attribution("3", read_at=NOW + 400)               # chain = đúng phần trực tiếp
    assert tm.gateway_attribution() == {"unattributed": 5, "attributed": 0}


def test_devnet_practice_never_books(monkeypatch):
    monkeypatch.setenv("TESTNET_ENABLED", "false")
    st = {}
    step(st, CLI(), book=False, network="devnet")
    r = step(st, CLI(), explorer={CH: paid()}, book=False, network="devnet", now=NOW + 300)
    assert r["booked"] == 0 and st[fd.KEY]["stats"]["paid"] == 1
    assert tm.record_direct_spend("1", "x", CH)["outcome"] == "skipped_simulation"


def test_channel_not_in_our_name_is_never_booked():
    st, alerts = {}, []
    step(st, CLI())
    r = step(st, CLI(), explorer={CH: paid(agent=OTHER)}, now=NOW + 300, alerts=alerts)
    assert r["booked"] == 0 and alerts and tm.load_ledger().get("session_cumulative") is None


def test_unfinalized_paid_channel_waits():
    st = {}
    step(st, CLI())
    nxt = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    r = step(st, nxt, explorer={CH: paid(head="best")}, now=NOW + 300)
    assert r["booked"] == 0 and CH in [p["channel"] for p in st[fd.KEY]["pending"]]


def test_refunded_channel_is_dropped_with_zero_spend():
    st = {}
    step(st, CLI())
    r = step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")),
             explorer={CH: {"agent": ADDR, "status": "timedout", "paymentStatus": "REFUNDED",
                            "observationHead": "finalized", "minerPaid": "0", "burned": "0"}}, now=NOW + 300)
    assert r["outcome"] == "opened" and st[fd.KEY]["stats"]["refunded"] == 1
    assert tm.load_ledger().get("session_cumulative") is None


def test_the_same_channel_is_booked_once_even_after_state_loss():
    st = {}
    step(st, CLI())
    saved = dict(st[fd.KEY])
    step(st, CLI(), explorer={CH: paid()}, now=NOW + 300)
    st2 = {fd.KEY: saved}                                                 # trạng thái cũ còn kênh chờ
    step(st2, CLI(), explorer={CH: paid()}, now=NOW + 600)
    assert tm.load_ledger()["session_cumulative"]["FLOP"] == "0.021"


# --- không chồng kênh, quá giờ, lỗi ----------------------------------------------------------

def test_a_settled_channel_awaiting_the_explorer_does_not_block_and_alerts_once_when_old():
    st, alerts = {}, []
    step(st, CLI())                                                    # CLI báo settle; explorer chưa có
    cli = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    assert step(st, cli, now=NOW + 300)["outcome"] == "opened"         # không chặn phiên mới
    idle = CLI()
    st[fd.KEY]["miners"][fd._mkey(MINER)]["wait_until"] = NOW + 10 ** 6   # chỉ để không mở thêm
    step(st, idle, now=NOW + fd.PENDING_ALERT_SEC + 10, alerts=alerts)
    step(st, idle, now=NOW + fd.PENDING_ALERT_SEC + 400, alerts=alerts)
    assert len(alerts) == 2 and all("khoá" in a for a in alerts)        # mỗi kênh báo đúng 1 lần


def test_a_failed_channel_blocks_only_its_own_miner():
    err = json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "miner acknowledgement timed out",
                      "channel": CH2})
    st = {}
    step(st, CLI(session=(1, "", err)))
    mst(st)["wait_until"] = 0                                          # hết nghỉ, kênh lỗi vẫn chưa xong
    cli = CLI()
    r = step(st, cli, now=NOW + 300)
    assert r["outcome"] == "pending" and cli.calls == []


def test_too_many_channels_awaiting_the_explorer_stop_new_sessions(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PENDING", "2")
    st = {fd.KEY: {"pending": [{"channel": "0x" + f"{i:064x}", "ts": NOW, "network": "testnet", "miner": MINER}
                               for i in range(2)]}}
    cli = CLI()
    r = step(st, cli)
    assert r["outcome"] == "pending" and cli.calls == []


def test_timeout_holds_new_sessions_and_alerts():
    st, alerts = {}, []
    r = step(st, CLI(session=(None, "", "")), alerts=alerts)
    assert r["outcome"] == "unknown_outcome" and alerts
    cli = CLI()
    assert step(st, cli, now=NOW + 3600)["outcome"] == "hold_unknown" and cli.calls == []
    assert step(st, cli, now=NOW + fd.UNKNOWN_HOLD_SEC + 1)["outcome"] == "opened"


def test_failure_with_a_channel_is_tracked_until_resolved():
    err = json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "miner acknowledgement timed out",
                      "channel": CH2, "recovery": "inspect finalized channel"})
    st = {}
    r = step(st, CLI(session=(1, "", err)))
    assert r["outcome"] == "error" and st[fd.KEY]["pending"][0]["channel"] == CH2
    assert mst(st)["wait_until"] == NOW + fd.ERROR_BACKOFF_SEC


def test_rpc_unreachable_backs_off_globally_and_briefly_without_blocking_the_miner():
    err = json.dumps({"ok": False, "code": "RPC_UNREACHABLE",
                      "message": "RPC unreachable: could not connect to wss://testnet.flop.network: RPC unreachable: "
                                 "connection to wss://testnet.flop.network timed out after 10 seconds"})
    st = {}
    r = step(st, CLI(session=(1, "", err)))
    assert r["outcome"] == "rpc_down"
    assert not mst(st).get("wait_until") and not mst(st).get("unknown_until")
    assert st[fd.KEY]["wait_until"] == NOW + fd.RPC_BACKOFF_SEC and fd.RPC_BACKOFF_SEC < fd.ERROR_BACKOFF_SEC
    assert not st[fd.KEY].get("pending") and not st[fd.KEY].get("unknown_escrow")
    assert float(st[fd.KEY]["day"]["escrow"]) == 0                     # từ chối rõ: trả lại trần ngày
    cli = CLI()
    assert step(st, cli, now=NOW + 60)["outcome"] == "backoff" and cli.calls == []
    assert step(st, CLI(), now=NOW + fd.RPC_BACKOFF_SEC + 1)["outcome"] == "opened"


def test_rpc_unreachable_stops_the_run_before_other_miners(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    err = json.dumps({"ok": False, "code": "RPC_UNREACHABLE", "message": "RPC unreachable: could not connect to "
                                                                       "wss://testnet.flop.network"})
    cli, st = MultiCLI(by_miner={k: (1, "", err) for k in (MINER, M2, M3)}), {}
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3))
    assert r["outcome"] == "rpc_down" and len(cli.miners()) == 1
    ms = st[fd.KEY]["miners"]
    assert all(not (ms.get(fd._mkey(k)) or {}).get("wait_until") for k in (MINER, M2, M3))


def test_cli_gets_a_longer_rpc_connect_bound(monkeypatch):
    cli = CLI()
    step({}, cli)
    cmd = cli.sessions()[0]["cmd"]
    assert cmd[cmd.index("--rpc-timeout") + 1] == str(fd.DEFAULT_RPC_TIMEOUT_MS)
    assert cmd.index("--rpc-timeout") < cmd.index("session")              # tuỳ chọn toàn cục: trước lệnh con
    monkeypatch.setenv("FLOP_DIRECT_RPC_TIMEOUT_MS", "999999")
    assert fd.rpc_timeout_ms() == fd.MAX_RPC_TIMEOUT_MS
    monkeypatch.setenv("FLOP_DIRECT_RPC_TIMEOUT_MS", "5")
    assert fd.rpc_timeout_ms() == fd.MIN_RPC_TIMEOUT_MS
    monkeypatch.setenv("FLOP_DIRECT_RPC_TIMEOUT_MS", "abc")
    assert fd.rpc_timeout_ms() == fd.DEFAULT_RPC_TIMEOUT_MS


def _rpc(ts_ms, syncing=False, fail=None):
    def call(method, params):
        if fail == method:
            raise ConnectionError("down")
        if method == "chain_getFinalizedHead":
            return "0x" + "ab" * 32
        if method == "state_getStorage":
            assert params[0] == fd._TIMESTAMP_NOW_KEY and params[1] == "0x" + "ab" * 32
            return "0x" + int(ts_ms).to_bytes(8, "little").hex()
        if method == "system_health":
            return {"isSyncing": syncing, "peers": 16}
        raise AssertionError(method)
    return call


def test_rpc_freshness_matches_the_sdk_sign_bound():
    now = 1_800_000_000_000
    assert fd.rpc_not_ready_reason(_rpc(now - 6_000), lambda: now) == ""
    why = fd.rpc_not_ready_reason(_rpc(now - 3_686_000, syncing=True), lambda: now)
    assert "3686s" in why and "đồng bộ" in why
    assert fd.rpc_not_ready_reason(_rpc(now + 60_000), lambda: now)           # đồng hồ lệch về tương lai cũng từ chối
    assert "không đọc được" in fd.rpc_not_ready_reason(_rpc(now, fail="state_getStorage"), lambda: now)


def test_stale_rpc_skips_the_session_without_holds_or_alerts():
    st, alerts, cli = {}, [], CLI()
    r = step(st, cli, alerts=alerts, rpc_ready_fn=lambda: "block finalized của RPC lệch 3686s")
    assert r["outcome"] == "rpc_down" and cli.sessions() == [] and alerts == []
    g = st[fd.KEY]
    assert g["wait_until"] == NOW + fd.RPC_LAG_BACKOFF_SEC and fd.RPC_LAG_BACKOFF_SEC < 300   # lượt 5 phút kế tiếp thử lại
    assert not mst(st).get("unknown_until") and not mst(st).get("wait_until")
    assert float((g.get("day") or {}).get("escrow") or 0) == 0 and not g.get("pending")
    calls = []
    r = step(st, CLI(), now=NOW + 300, rpc_ready_fn=lambda: calls.append(1) or "")
    assert r["outcome"] == "opened" and calls == [1]


def test_rpc_check_error_is_treated_as_not_ready():
    def boom():
        raise TimeoutError
    st, cli = {}, CLI()
    assert step(st, cli, rpc_ready_fn=boom)["outcome"] == "rpc_down" and cli.sessions() == []


def test_no_offer_backs_off_without_a_channel():
    err = json.dumps({"ok": False, "code": "SESSION_FAILED",
                      "message": "no live signed offer for the named miner and model within maxFlop", "channel": None})
    st = {}
    r = step(st, CLI(session=(1, "", err)))
    assert r["outcome"] == "no_offer" and st[fd.KEY].get("pending") == []


def test_unknown_settlement_outcome_holds_like_a_timeout():
    err = json.dumps({"ok": False, "code": "SESSION_FAILED",
                      "message": "cooperative settlement outcome unknown; inspect finalized history before recovery",
                      "channel": CH2})
    st, alerts = {}, []
    assert step(st, CLI(session=(1, "", err)), alerts=alerts)["outcome"] == "unknown_outcome" and alerts
    assert mst(st)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC


def test_unsupported_cli_option_stops_for_a_day():
    err = json.dumps({"ok": False, "code": "CLI_ERROR", "message": "error: unknown option '--via'"})
    st, alerts = {}, []
    assert step(st, CLI(session=(1, "", err)), alerts=alerts)["outcome"] == "unsupported" and alerts
    assert st[fd.KEY]["wait_until"] == NOW + fd.UNSUPPORTED_BACKOFF_SEC       # dừng CHUNG, mọi miner


def test_success_without_a_valid_channel_id_is_treated_as_unknown():
    st = {}
    r = step(st, CLI(session=(0, json.dumps({"ok": True, "channel": "nope"}), "")))
    assert r["outcome"] == "unknown_outcome" and mst(st)["unknown_until"] > NOW


def test_daily_escrow_cap(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "1")
    st, offers = {}, [offer(min_escrow=5 * 10 ** 17)]                       # 0.5 FLOP mỗi phiên theo offer
    for i in range(3):
        step(st, CLI(), explorer={CH: paid()}, now=NOW + i * 300, offers=offers)
        st[fd.KEY]["pending"] = []
    assert st[fd.KEY]["last_outcome"] == "daily_cap" and st[fd.KEY]["day"]["escrow"] == 1.0


# --- escrow theo offer miner công bố (escrow là chi phí) -----------------------------------------

def _max_flop(cli):
    run = cli.sessions()[0]["cmd"]
    return run[run.index("--max-flop") + 1]


def test_escrow_is_the_offers_min_escrow_when_not_set():
    cli = CLI()
    r = step({}, cli, offers=[offer(min_escrow=216 * 10 ** 15)])
    assert r["outcome"] == "opened" and _max_flop(cli) == "0.216"
    assert r["escrow"] == "0.216" and r["escrow_src"] == "offer"


def test_the_cheapest_offer_of_the_model_sets_the_escrow():
    cli = CLI()
    step({}, cli, offers=[offer(min_escrow=3 * 10 ** 17), offer(min_escrow=2 * 10 ** 17)])
    assert _max_flop(cli) == "0.2"


def test_exact_raw_amount_is_preserved(monkeypatch):
    cli = CLI()
    step({}, cli, offers=[offer(min_escrow=123456789012345678)])
    assert _max_flop(cli) == "0.123456789012345678"                    # đủ 18 chữ số lẻ, không làm tròn
    monkeypatch.setenv("FLOP_DIRECT_ESCROW_CAP", "2")
    monkeypatch.setenv("FLOP_DIRECT_MAX_OVERPAY", "0")                  # phiên 8 token: chỉ kiểm độ chính xác số
    cli = CLI()
    step({}, cli, offers=[offer(min_escrow=1050496031746020001)])       # kênh devnet thật: escrow 1.0505
    assert _max_flop(cli) == "1.050496031746020001"


def test_offer_above_the_escrow_cap_is_not_bought(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_OVERPAY", "0")                  # phiên 8 token: chỉ kiểm trần escrow
    monkeypatch.setenv("FLOP_DIRECT_ESCROW_CAP", "1")
    cli = CLI()
    r = step({}, cli, offers=[offer(min_escrow=2 * 10 ** 18)])          # 2 FLOP > trần mặc định 1
    assert r["outcome"] == "no_offer" and "FLOP_DIRECT_ESCROW_CAP" in r["reason"] and cli.calls == []
    monkeypatch.setenv("FLOP_DIRECT_ESCROW_CAP", "3")
    assert step({}, CLI(), offers=[offer(min_escrow=2 * 10 ** 18)])["outcome"] == "opened"
    monkeypatch.setenv("FLOP_DIRECT_ESCROW_CAP", "5000")                 # trần cứng 200 vẫn áp
    assert step({}, CLI(), offers=[offer(min_escrow=300 * 10 ** 18)])["outcome"] == "no_offer"


def test_no_offer_means_no_cli_call():
    cli, st = CLI(), {}
    r = step(st, cli, offers=[])
    assert r["outcome"] == "no_offer" and cli.calls == [] and mst(st)["wait_until"] == NOW + fd.ERROR_BACKOFF_SEC


@pytest.mark.parametrize("bad", [
    offer(miner=OTHER),                                  # miner khác
    offer(forward={"price": "1"}),                       # offer forward (không phải spot)
    offer(max_turns=0),
    offer(min_escrow=-1),
    offer(model_hash="0xnothex"),
    {"offer": "garbage"}, "garbage", None,
])
def test_unusable_offer_rows_are_ignored(bad):
    cli = CLI()
    assert step({}, cli, offers=[bad])["outcome"] == "no_offer" and cli.calls == []


def test_several_models_need_an_explicit_model_hash(monkeypatch):
    rows = [offer(min_escrow=10 ** 17, model_hash=MH), offer(min_escrow=4 * 10 ** 17, model_hash=MH2)]
    cli = CLI()
    r = step({}, cli, offers=rows)
    assert r["outcome"] == "no_offer" and "FLOP_DIRECT_MODEL_HASH" in r["reason"] and cli.calls == []
    monkeypatch.setenv("FLOP_DIRECT_MODEL_HASH", MH2)
    cli = CLI()
    assert step({}, cli, offers=rows)["outcome"] == "opened" and _max_flop(cli) == "0.4"


def test_model_hash_without_a_matching_offer(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MODEL_HASH", MH2)
    cli = CLI()
    assert step({}, cli, offers=[offer(model_hash=MH)])["outcome"] == "no_offer" and cli.calls == []


def test_bad_model_hash_setting(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MODEL_HASH", "abc")
    assert step({}, CLI())["outcome"] == "unconfigured"


def test_fixed_escrow_below_the_offer_minimum_is_refused_before_the_cli(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.05")
    cli = CLI()
    r = step({}, cli, offers=[offer(min_escrow=2 * 10 ** 17)])
    assert r["outcome"] == "no_offer" and "minEscrow" in r["reason"] and cli.calls == []


def test_fixed_escrow_at_or_above_the_offer_minimum_is_used(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.3")
    cli = CLI()
    r = step({}, cli, offers=[offer(min_escrow=2 * 10 ** 17)])
    assert r["outcome"] == "opened" and _max_flop(cli) == "0.3" and r["escrow_src"] == "fixed"


def test_offer_lookup_failure_backs_off_briefly():
    def boom(miner, mh):
        raise RuntimeError("explorer down")
    cli, st = CLI(), {}
    r = step(st, cli, offers_fn=boom)
    assert r["outcome"] == "offer_lookup_error" and cli.calls == [] and mst(st)["wait_until"] == NOW + 900


def test_force_mode_with_fixed_escrow_does_not_need_offers(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_VIA", "force")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.2")
    cli = CLI()
    assert step({}, cli, offers=[])["outcome"] == "opened" and _max_flop(cli) == "0.2"


def test_without_offers_or_fixed_escrow_nothing_runs():
    cli = CLI()
    r = fd.run_step({}, agent_key=KEY, now=NOW, prompt="p", network="testnet", fetch_channel=lambda c: None,
                    runner=cli, log=lambda m: None)
    assert r["outcome"] == "unconfigured" and cli.calls == []


def test_not_enough_run_time_skips(monkeypatch):
    cli = CLI()
    r = step({}, cli, deadline=1000.0, clock=lambda: 900.0)
    assert r["outcome"] == "run_budget" and cli.calls == []


def test_last_json_reads_the_cli_agent_line():
    assert fd.last_json('banner\n{"ok":true,"channel":"0x1"}\n') == {"ok": True, "channel": "0x1"}
    assert fd.last_json("not json") is None


# --- nối vào agent_cron -------------------------------------------------------------------

def test_agent_step_wires_explorer_prompts_and_booking(monkeypatch):
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "q1|q2")
    cli = CLI()
    monkeypatch.setattr(fd, "_run", cli)
    seen = []

    class _R:
        status_code = 200

        def __init__(self, data):
            self._d = data

        def json(self):
            return {"data": self._d}

        def raise_for_status(self):
            return None

    def get(url, **k):
        from urllib.parse import urlencode
        seen.append(url + ("?" + urlencode(k["params"]) if k.get("params") else ""))
        if "/api/session-offers" in url:
            class _O(_R):
                def json(self):
                    return {"data": [offer()], "pagination": {"total": 1}}
            return _O(None)
        return _R(paid())

    monkeypatch.setattr(ac.requests, "get", get)
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    st = {}
    assert ac.direct_session_step(st, KEY, NOW) == "opened"
    assert "q1" in cli.sessions()[0]["cmd"][cli.sessions()[0]["cmd"].index("--prompt") + 1]
    status = ac.direct_session_step(st, KEY, NOW + 300)
    assert status.startswith("pending") or status.startswith("opened")
    assert any(u.endswith(f"/api/compute-channels/{CH}") and "testnet.flopscan.io" in u for u in seen)
    assert any("/api/session-offers?" in u and f"miner={MINER}" in u for u in seen)
    assert tm.load_ledger()["session_cumulative"]["FLOP"] == "0.021"


def test_agent_step_skips_sessions_while_the_rpc_is_stale(monkeypatch):
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "q1|q2")
    cli = CLI()
    monkeypatch.setattr(fd, "_run", cli)
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    seen = []

    def stale(call):
        seen.append(call)
        return "block finalized của RPC lệch 3686s"

    monkeypatch.setattr(ac, "direct_rpc_not_ready", stale)

    class _R:
        status_code = 200

        def json(self):
            return {"data": [offer()], "pagination": {"total": 1}}

        def raise_for_status(self):
            return None

    monkeypatch.setattr(ac.requests, "get", lambda url, **k: _R())
    st = {}
    status = ac.direct_session_step(st, KEY, NOW)
    assert status.startswith("rpc_down") and cli.sessions() == [] and len(seen) == 1
    assert st[fd.KEY]["wait_until"] == NOW + fd.RPC_LAG_BACKOFF_SEC


def test_agent_step_is_off_by_default(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_ENABLED")
    assert ac.direct_session_step({}, KEY, NOW) == "off"


# --- nhiều phiên mỗi lượt + nhiều miner ------------------------------------------------------

M2 = fg.ss58_encode(bytes([5]) * 32)
M3 = fg.ss58_encode(bytes([6]) * 32)


class MultiCLI(CLI):
    """CLI giả: mỗi phiên một kênh mới; `by_miner` = kịch bản riêng cho từng miner (mặc định thành công)."""

    def __init__(self, by_miner=None, clock=None, cost=0):
        super().__init__()
        self.by_miner, self.n, self.clock, self.cost = by_miner or {}, 0, clock, cost

    def __call__(self, cmd, env, timeout):
        if "session" not in cmd:
            return super().__call__(cmd, env, timeout)
        self.calls.append({"cmd": list(cmd), "env": dict(env), "timeout": timeout})
        if self.clock is not None:
            self.clock[0] += self.cost
        miner = cmd[cmd.index("--miner") + 1]
        if miner in self.by_miner:
            return self.by_miner[miner]
        self.n += 1
        return 0, json.dumps({"ok": True, "channel": "0x" + f"{self.n:064x}", "settle_tx": "0x01"}), ""

    def miners(self):
        return [c["cmd"][c["cmd"].index("--miner") + 1] for c in self.sessions()]


def _offers_for(*miners):
    return lambda miner, mh: [offer(miner=miner, model_hash=mh or MH)] if miner in miners else []


@pytest.fixture
def three_miners(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_MINER")
    monkeypatch.delenv("FLOP_DIRECT_ENDPOINT")
    monkeypatch.setenv("FLOP_DIRECT_MINERS", f"{MINER} https://m1.example\n{M2} https://m2.example qwen/qwen3-14b; "
                                             f"{M3} https://m3.example qwen/qwen3-8b {MH2}")


def test_several_sessions_per_run_with_one_keystore_and_distinct_prompts(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "4")
    cli, st = MultiCLI(), {}
    r = step(st, cli, prompts=["p0", "p1", "p2", "p3", "p4"])
    assert r["outcome"] == "opened" and r["opened"] == 4 and len(st[fd.KEY]["pending"]) == 4
    assert sum(1 for c in cli.calls if "import" in c["cmd"]) == 1         # keystore nạp MỘT lần
    prompts = [c["cmd"][c["cmd"].index("--prompt") + 1] for c in cli.sessions()]
    assert prompts == ["p0", "p1", "p2", "p3"]
    step(st, MultiCLI(), prompts=["p0", "p1", "p2", "p3", "p4"], now=NOW + 300)
    assert st[fd.KEY]["prompt_idx"] == 8


def test_sessions_stop_when_the_run_budget_runs_out(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "10")
    monkeypatch.setenv("FLOP_DIRECT_RPC_TIMEOUT_MS", "10000")              # +10 s chờ kết nối RPC mỗi phiên
    monkeypatch.setenv("FLOP_DIRECT_TIMEOUT_SEC", "100")
    clock = [0.0]
    cli = MultiCLI(clock=clock, cost=100)
    no_dur = offer()
    no_dur["offer"]["maxDuration"] = "0"                                  # không có thời hạn -> timeout theo cấu hình
    r = step({}, cli, deadline=450.0, clock=lambda: clock[0], offers=[no_dur])
    assert r["opened"] == 4 and "thời gian" in r["reason"]              # bắt đầu ở 0..300 ok; 400+130 > 450


def test_daily_cap_stops_mid_run(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "10")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "0.12")
    st = {}
    r = step(st, MultiCLI())                                             # offer 0.05 FLOP mỗi phiên
    assert r["opened"] == 2 and "trần" in r["reason"] and st[fd.KEY]["day"]["escrow"] == pytest.approx(0.1)


def test_miners_list_is_parsed_and_rotated(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "4")
    cli, st = MultiCLI(), {}
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3))
    assert cli.miners() == [MINER, M2, M3, MINER]
    s = {c["cmd"][c["cmd"].index("--miner") + 1]: c["cmd"] for c in cli.sessions()}
    assert s[M2][s[M2].index("--endpoint") + 1] == "https://m2.example"
    assert s[M2][s[M2].index("--model") + 1] == "qwen/qwen3-14b"
    assert s[MINER][s[MINER].index("--model") + 1] == "qwen/qwen2.5-0.5b-instruct"   # mặc định FLOP_DIRECT_MODEL
    cli2 = MultiCLI()
    step(st, cli2, offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)
    assert cli2.miners()[0] == M2                                        # lượt sau tiếp vòng xoay


def test_miner_entry_model_hash_is_used_for_its_offers(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    seen = []

    def offers_fn(miner, mh):
        seen.append((miner, mh))
        return [offer(miner=miner, model_hash=mh or MH)]

    step({}, MultiCLI(), offers_fn=offers_fn)
    assert (M3, MH2) in seen


def test_a_miner_without_offers_is_skipped_for_the_others(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    cli, st = MultiCLI(), {}
    r = step(st, cli, offers_fn=_offers_for(M2, M3))
    assert set(cli.miners()) == {M2, M3} and MINER not in cli.miners() and r["opened"] == 3
    assert mst(st, MINER)["wait_until"] == NOW + fd.ERROR_BACKOFF_SEC


def test_offers_are_looked_up_once_per_miner_per_run(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "6")
    calls = []

    def offers_fn(miner, mh):
        calls.append(miner)
        return [offer(miner=miner, model_hash=mh or MH)]

    step({}, MultiCLI(), offers_fn=offers_fn)
    assert sorted(calls) == sorted([MINER, M2, M3])


def test_a_timed_out_miner_is_held_while_the_others_continue(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    cli, st, alerts = MultiCLI(by_miner={M2: (None, "", "")}), {}, []
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), alerts=alerts)
    assert r["opened"] == 3 and cli.miners().count(M2) == 1 and alerts
    assert mst(st, M2)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC
    cli2 = MultiCLI()
    step(st, cli2, offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)
    assert M2 not in cli2.miners()


def test_a_failed_channel_blocks_only_that_miner(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    err = json.dumps({"ok": False, "message": "miner acknowledgement timed out", "channel": CH2})
    st = {}
    step(st, MultiCLI(by_miner={M3: (1, "", err)}), offers_fn=_offers_for(MINER, M2, M3))
    for v in st[fd.KEY]["miners"].values():
        v["wait_until"] = 0
    cli = MultiCLI()
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)
    assert M3 not in cli.miners() and set(cli.miners()) == {MINER, M2}


def test_unsupported_option_stops_every_miner(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    err = json.dumps({"ok": False, "message": "error: unknown option '--via'"})
    cli = MultiCLI(by_miner={MINER: (1, "", err)})
    st = {}
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3))
    assert r["outcome"] == "unsupported" and cli.miners() == [MINER]
    assert step(st, MultiCLI(), offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)["outcome"] == "backoff"


def test_cli_too_old_for_the_chain_runtime_is_our_fault_not_the_miners(monkeypatch, three_miners):
    # 30/11 07:17Z: runtime testnet 1014042, SDK trong image v0.1.538 chỉ nhận tới 1014041 -> mọi phiên hỏng và agent
    # chặn từng miner (lỗi 3 lần liền — nghỉ 4h) dù lỗi nằm ở CLI của mình.
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    err = json.dumps({"ok": False, "message": "Unsupported runtime spec version 1014042; qualified spec versions are "
                                              "1013000, 1014040, 1014041"})
    cli = MultiCLI(by_miner={MINER: (1, "", err)})
    st, alerts = {}, []
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), alerts=alerts)
    g = st[fd.KEY]
    assert r["outcome"] == "cli_outdated" and cli.miners() == [MINER]               # dừng ngay, không thử miner khác
    assert not mst(st).get("fail_streak") and not mst(st).get("wait_until")         # không chặn miner
    assert g["wait_until"] == NOW + fd.RUNTIME_OLD_BACKOFF_SEC and len(alerts) == 1
    assert g["day"]["escrow"] == 0                                                   # chưa mở kênh: trả lại trần ngày
    assert step(st, MultiCLI(), offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)["outcome"] == "backoff"
    cli2 = MultiCLI(by_miner={MINER: (1, "", err)})
    step(st, cli2, offers_fn=_offers_for(MINER, M2, M3), now=NOW + fd.RUNTIME_OLD_BACKOFF_SEC + 60, alerts=alerts)
    assert len(alerts) == 1                                                          # báo một lần mỗi image


def test_own_wallet_and_denied_entries_are_dropped_but_others_used(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_MINER")
    monkeypatch.delenv("FLOP_DIRECT_ENDPOINT")
    own = fg.ss58_encode(fg._raw_pub(KEY), prefix=0)
    monkeypatch.setenv("FLOP_DIRECT_MINERS", f"{own} https://a.example, {OTHER} https://b.example, {M2} https://c.example")
    monkeypatch.setenv("FLOP_DIRECT_DENY_MINERS", OTHER)
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "2")
    cli = MultiCLI()
    r = step({}, cli, offers_fn=_offers_for(own, OTHER, M2))
    assert set(cli.miners()) == {M2} and r["opened"] == 2


def test_duplicate_miner_under_another_prefix_is_listed_once(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MINERS", f"{MINER} https://a.example; "
                                             f"{fg.ss58_encode(bytes([7]) * 32, prefix=0)} https://b.example")
    cfg, errs = fd.config()
    assert errs == [] and len(cfg["miners"]) == 1 and cfg["miners"][0]["endpoint"] == "https://a.example"


@pytest.mark.parametrize("raw,why", [
    ("5notanaddress https://a.example", "SS58"),
    (f"{MINER}", "cần"),
    (f"{MINER} http://a.example", "https://"),
    (f"{MINER} https://a.example qwen!model", "ký tự lạ"),
    (f"{MINER} https://a.example qwen 0xnothex", "hash"),
])
def test_bad_miner_entries_are_reported(monkeypatch, raw, why):
    monkeypatch.setenv("FLOP_DIRECT_MINERS", raw)
    cli = MultiCLI()
    r = step({}, cli)
    assert r["outcome"] == "unconfigured" and why in r["reason"] and cli.calls == []


# --- định cỡ phiên theo việc thật (giá × GFLOP, công suất miner, học từ kênh đã settle) ------------

from decimal import Decimal  # noqa: E402

LONG = "Explain the trade-offs of optimistic versus pessimistic locking in distributed databases. " * 4


def _plan(**kw):
    base = dict(prompt=LONG, max_tokens=1024, gn_per_token=28.0, cap_gfs=130.0, price=Decimal("0.003"),
                min_escrow=Decimal("0.05"), escrow_cap=Decimal("100"), settle_target=300, margin=0.2)
    base.update(kw)
    return fd.plan_session(**base)


def test_big_model_on_a_strong_miner_is_sized_up_to_the_escrow_cap():
    plan, why = _plan()
    ptok = len(LONG) // 4
    unit = Decimal("0.003") * Decimal("28") * Decimal("1.2")
    assert plan["max_tokens"] == int(Decimal(100) / unit) - ptok            # trần escrow cắt trước thời gian
    assert Decimal(plan["escrow"]) <= Decimal(100) and Decimal(plan["escrow"]) > Decimal(95)
    assert plan["gn_est"] == pytest.approx(28.0 * (ptok + plan["max_tokens"]))


def test_the_settle_time_bounds_the_session_on_a_weaker_miner():
    plan, _ = _plan(cap_gfs=32.0)
    ptok = len(LONG) // 4
    assert plan["max_tokens"] == int(32.0 * 300 / 28.0) - ptok
    assert plan["gn_est"] <= 32.0 * 300 + 1e-6                              # settle trong ~300 s


def test_offer_max_duration_shortens_the_window():
    plan, _ = _plan(cap_gfs=130.0, max_duration=60)
    assert plan["gn_est"] <= 130.0 * 60 + 1e-6


def test_a_miner_too_weak_for_the_model_is_skipped():
    plan, why = _plan(gn_per_token=54.0, cap_gfs=10.0)
    assert plan is None and "GFLOP/s" in why


def test_escrow_never_goes_below_the_offer_minimum():
    plan, _ = _plan(prompt="hi", max_tokens=16, gn_per_token=1.0, min_escrow=Decimal("0.5"))
    assert plan["escrow"] == "0.5"


def test_offer_minimum_above_the_cap_is_refused():
    plan, why = _plan(min_escrow=Decimal("150"))
    assert plan is None and "FLOP_DIRECT_ESCROW_CAP" in why


def test_cap_too_small_for_even_the_minimum_session():
    plan, why = _plan(escrow_cap=Decimal("0.5"))
    assert plan is None and "trần" in why


@pytest.mark.parametrize("slug,size", [("Qwen/Qwen3-14B", 14.0), ("qwen/qwen2.5-0.5b-instruct", 0.5),
                                       ("NousResearch/Arete-27B", 27.0), ("Qwen/Qwen3.8-27B", 27.0),
                                       ("flop-ops-demo", None), ("llama-3-70b-instruct", 70.0)])
def test_model_size_from_slug(slug, size):
    assert fd.model_size_b(slug) == size


def test_session_uses_the_planned_tokens_and_escrow(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    cli = CLI()
    r = step({}, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0, price_fn=lambda mh: Decimal("0.003"))
    run = cli.sessions()[0]["cmd"]
    tok, esc = int(run[run.index("--max-tokens") + 1]), Decimal(run[run.index("--max-flop") + 1])
    assert r["outcome"] == "opened" and 800 < tok <= 1024 and Decimal(95) < esc <= Decimal(100)


def test_unknown_miner_capacity_falls_back_to_a_small_safe_session(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    cli = CLI()
    step({}, cli, prompt=LONG)                                               # không biết cap -> 10 GFLOP/s
    run = cli.sessions()[0]["cmd"]
    assert int(run[run.index("--max-tokens") + 1]) == int(10 * 300 / 28.0) - len(LONG) // 4


def test_the_rest_of_the_daily_cap_shrinks_the_last_session(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "5")
    st, cli = {}, MultiCLI()
    r = step(st, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0)            # ~100 FLOP/phiên > trần ngày 25
    esc = Decimal(cli.sessions()[0]["cmd"][cli.sessions()[0]["cmd"].index("--max-flop") + 1])
    assert r["opened"] == 1 and Decimal(24) < esc <= Decimal(25)            # thu cho vừa 25, không bỏ hẳn
    assert r["reason"] and "trần" in r["reason"]
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    r = step({}, MultiCLI(), prompt=LONG, miner_cap_fn=lambda m: 130.0)
    assert r["opened"] == 5


def test_settled_channels_teach_gflops_per_token_and_miner_capacity(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    st = {}
    cli = CLI(session=(0, json.dumps({"ok": True, "channel": CH, "completion_tokens": "400"}), ""))
    step(st, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0)
    ptok = len(LONG) // 4
    info = {**paid(), "aggregateGn": str(20 * (ptok + 400)), "capGflopsPerSec": 60}
    nxt = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    step(st, nxt, prompt=LONG, explorer={CH: info}, now=NOW + 300, miner_cap_fn=lambda m: 130.0)
    assert st[fd.KEY]["gnpt"][MH] == pytest.approx(20.0)                     # GFLOP/token đo được
    assert mst(st)["cap"] == 60.0                                            # công suất thật thay ước lượng
    run = nxt.sessions()[0]["cmd"]
    assert int(run[run.index("--max-tokens") + 1]) == int(60 * 300 / 20.0) - ptok


def test_learning_is_smoothed():
    g, ms = {"gnpt": {MH: 10.0}}, {}
    fd._learn(g, ms, {"model_hash": MH, "ptok": 10, "completion_tokens": 90, "miner": MINER},
              {"aggregateGn": "3000", "capGflopsPerSec": 50})
    assert g["gnpt"][MH] == pytest.approx(10 * 0.5 + 30 * 0.5) and ms[fd._mkey(MINER)]["cap"] == 50.0


def test_learning_ignores_bad_numbers():
    g, ms = {}, {}
    fd._learn(g, ms, {"model_hash": MH, "ptok": 0, "completion_tokens": None, "miner": MINER},
              {"aggregateGn": "abc", "capGflopsPerSec": "x"})
    assert g == {} and ms == {}


def test_price_from_the_registry_and_override(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "64")
    cli = CLI()
    step({}, cli, prompt="hi there", price_fn=lambda mh: Decimal("0.03"))   # giá x10
    esc_registry = Decimal(cli.sessions()[0]["cmd"][cli.sessions()[0]["cmd"].index("--max-flop") + 1])
    monkeypatch.setenv("FLOP_DIRECT_PRICE_PER_GN", "0.003")
    cli = CLI()
    step({}, cli, prompt="hi there", price_fn=lambda mh: Decimal("0.03"))   # biến môi trường thắng
    esc_env = Decimal(cli.sessions()[0]["cmd"][cli.sessions()[0]["cmd"].index("--max-flop") + 1])
    assert esc_registry == pytest.approx(esc_env * 10, rel=0.01)


def test_capacity_lookup_failure_uses_the_safe_default(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")

    def boom(miner):
        raise RuntimeError("explorer down")

    cli = CLI()
    assert step({}, cli, prompt=LONG, miner_cap_fn=boom)["outcome"] == "opened"
    run = cli.sessions()[0]["cmd"]
    assert int(run[run.index("--max-tokens") + 1]) == int(10 * 300 / 28.0) - len(LONG) // 4


# --- lỗi rõ ràng trước khi mở kênh không được "ăn" trần ngày -------------------------------------------------

def test_a_clean_refusal_before_any_channel_releases_the_daily_reservation(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "0.12")
    err = json.dumps({"ok": False, "code": "INSUFFICIENT_FUNDS", "message": "insufficient balance"})
    st = {}
    r = step(st, CLI(session=(1, "", err)))
    assert r["outcome"] == "error" and st[fd.KEY]["day"]["escrow"] == 0.0


@pytest.mark.parametrize("session", [
    (1, "", json.dumps({"ok": False, "message": "miner acknowledgement timed out", "channel": CH2})),  # có kênh
    (1, "", json.dumps({"ok": False, "message": "session outcome unknown"})),                        # mơ hồ
    (1, "", "Segmentation fault"),                                                                    # không JSON
    (None, "", ""),                                                                                   # quá giờ
])
def test_ambiguous_or_channel_failures_keep_the_daily_reservation(session):
    st = {}
    step(st, CLI(session=session))
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(0.05)


# --- trải đều trong ngày (đường cộng dồn, đuổi kịp khi lượt lỗi) -----------------------------------------------

DAY_START = NOW - NOW % 86400                                                  # NOW = 08:00 UTC


def _pcfg(**kw):
    base = {"per_day": 2000.0, "pace": True, "pace_window": 20.0, "pace_jitter": 0.0}
    base.update(kw)
    return base


def test_pace_limit_is_a_cumulative_line_reaching_the_full_cap_before_day_end():
    assert fd.pace_limit(_pcfg(), DAY_START) == (pytest.approx(100.0), True)            # 00:00 -> 1/20
    assert fd.pace_limit(_pcfg(), DAY_START + 8 * 3600) == (pytest.approx(900.0), True)
    assert fd.pace_limit(_pcfg(), DAY_START + 19 * 3600) == (2000.0, False)             # hết cửa sổ: cả trần
    assert fd.pace_limit(_pcfg(), DAY_START + 23 * 3600 + 3599) == (2000.0, False)
    assert fd.pace_limit(_pcfg(pace=False), DAY_START) == (2000.0, False)
    assert fd.pace_limit(_pcfg(per_day=0.0), DAY_START) == (0.0, False)


def test_pace_jitter_is_bounded_and_stable_within_the_hour():
    ratios = {round(fd.pace_limit(_pcfg(pace_jitter=0.2), DAY_START + 8 * 3600 + s, salt="w")[0]
                    / fd.pace_limit(_pcfg(), DAY_START + 8 * 3600 + s)[0], 9) for s in (0, 900, 3599)}
    assert len(ratios) == 1 and 0.8 - 1e-9 <= ratios.pop() <= 1.2 + 1e-9                # cùng hệ số cả giờ
    other_hours = {round(fd.pace_limit(_pcfg(pace_jitter=0.2), DAY_START + h * 3600, salt="w")[0]
                         / ((h + 1) / 20 * 2000), 6) for h in range(15)}
    assert len(other_hours) > 1                                                         # thật sự lệch theo giờ


def test_pace_is_on_by_default(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_PACE")
    cfg, errs = fd.config()
    assert errs == [] and cfg["pace"] is True and cfg["pace_window"] == 20 and cfg["pace_jitter"] == 0.2


@pytest.fixture
def paced_big(monkeypatch):
    for k, v in {"FLOP_DIRECT_PACE": "on", "FLOP_DIRECT_PACE_JITTER_PCT": "0", "FLOP_DIRECT_MAX_PER_DAY": "2000",
                 "FLOP_DIRECT_MAX_TOKENS": "1024", "FLOP_DIRECT_MODEL": "Qwen/Qwen3-14B",
                 "FLOP_DIRECT_MAX_PER_RUN": "10"}.items():
        monkeypatch.setenv(k, v)


def _day_state(escrow):
    return {fd.KEY: {"day": {"day": time.strftime("%Y-%m-%d", time.gmtime(NOW)), "escrow": escrow}}}


def test_behind_schedule_catches_up_within_the_run(paced_big):
    cli = MultiCLI()
    st = _day_state(300.0)                                                              # 08:00: được 900
    r = step(st, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0)
    assert r["opened"] == 6 and st[fd.KEY]["day"]["escrow"] == pytest.approx(900.0, abs=1)


def test_on_schedule_waits_and_says_why(paced_big):
    cli = MultiCLI()
    r = step(_day_state(860.0), cli, prompt=LONG, miner_cap_fn=lambda m: 130.0)        # còn 40 < phần giờ 83
    assert r["outcome"] == "paced" and cli.sessions() == [] and "trải đều" in r["reason"]


def test_after_the_window_the_remainder_is_spent_even_in_a_small_session(paced_big):
    cli = MultiCLI()
    st = _day_state(1960.0)
    r = step(st, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0, now=DAY_START + 20 * 3600)
    assert r["opened"] == 1 and st[fd.KEY]["day"]["escrow"] == pytest.approx(2000.0, abs=0.5)


def test_failed_runs_lose_nothing_over_a_day(paced_big):
    """Mô phỏng 1 ngày, lượt 5 phút; hỏng 6 giờ liền (02:00–08:00) + cứ 3 lượt hỏng 1 -> vẫn đủ 2000."""
    class Settled:                                                                      # mọi kênh settle kịp
        def get(self, cid):
            return paid()

    st, opened, cli = {}, 0, MultiCLI()
    for i in range(288):
        t = DAY_START + i * 300
        hour = (t - DAY_START) // 3600
        if 2 <= hour < 8 or i % 3 == 0:
            continue
        r = step(st, cli, explorer=Settled(), prompt=LONG, miner_cap_fn=lambda m: 130.0, now=t)
        opened += r.get("opened", 0)
        assert st[fd.KEY]["day"]["escrow"] <= fd.pace_limit(fd.config()[0], t)[0] + 1e-6
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(2000.0, abs=0.5) and opened <= 30


# --- audit 2026-11-13: 6 mục -------------------------------------------------------------------------------------

def test_learning_skips_gflops_per_token_without_completion_tokens():
    g, ms = {"gnpt": {MH: 28.0}}, {}
    fd._learn(g, ms, {"model_hash": MH, "ptok": 80, "miner": MINER},             # CLI không trả completion_tokens
              {"aggregateGn": str(28 * 1080), "capGflopsPerSec": 90})
    assert g["gnpt"][MH] == 28.0 and ms[fd._mkey(MINER)]["cap"] == 90.0          # công suất vẫn học


def test_missing_completion_tokens_does_not_stop_later_sessions(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    st = {}
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH}), "")), prompt=LONG,
         miner_cap_fn=lambda m: 130.0)
    info = {**paid(), "aggregateGn": str(28 * (len(LONG) // 4 + 1000)), "capGflopsPerSec": 130}
    nxt = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    r = step(st, nxt, prompt=LONG, explorer={CH: info}, now=NOW + 300, miner_cap_fn=lambda m: 130.0)
    run = nxt.sessions()[0]["cmd"]
    assert r["outcome"] == "opened" and int(run[run.index("--max-tokens") + 1]) > 800


def test_zero_min_escrow_offer_is_usable():
    cli = CLI()
    r = step({}, cli, offers=[offer(min_escrow=0)])
    run = cli.sessions()[0]["cmd"]
    assert r["outcome"] == "opened" and Decimal(run[run.index("--max-flop") + 1]) > 0


def test_docker_containers_are_named_per_call():
    cli = CLI()
    step({}, cli)
    names = [c["cmd"][c["cmd"].index("--name") + 1] for c in cli.calls]
    assert len(names) == 2 and len(set(names)) == 2 and all(n.startswith("flop-direct-") for n in names)
    for c in cli.calls:                                                       # tên nằm TRƯỚC image
        assert c["cmd"].index("--name") < c["cmd"].index(fd.DEFAULT_IMAGE)


def test_timeout_kills_the_named_container(monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "run"]:
            raise fd.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return fd.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(fd.subprocess, "run", fake_run)
    cmd = ["docker", "run", "--rm", "--name", "flop-direct-abc", "img", "session", "run"]
    assert fd._run(cmd, {}, 5) == (None, "", "")
    assert calls[-1] == ["docker", "kill", "flop-direct-abc"]
    calls.clear()
    assert fd._run(["node", "cli.js"], {}, 5) == (0, "", "")                  # lệnh cục bộ: không gọi docker kill
    assert ["docker", "kill"] not in [c[:2] for c in calls]


def test_balance_shrinks_the_session_to_what_the_wallet_holds(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    cli = CLI()
    r = step({}, cli, prompt=LONG, miner_cap_fn=lambda m: 130.0, balance_fn=lambda a: Decimal("40.5"))
    run = cli.sessions()[0]["cmd"]
    assert r["outcome"] == "opened" and Decimal(run[run.index("--max-flop") + 1]) <= Decimal(40)
    assert Decimal(run[run.index("--max-flop") + 1]) > Decimal(38)


def test_low_balance_stops_without_calling_the_cli_or_backing_off():
    cli, st = CLI(), {}
    r = step(st, cli, balance_fn=lambda a: Decimal("0.3"))                   # < phí chừa 0.5
    assert r["outcome"] == "low_balance" and cli.calls == [] and not mst(st).get("wait_until")
    r = step(st, CLI(), balance_fn=lambda a: Decimal("0.52"), offers=[offer(min_escrow=5 * 10 ** 16)])
    assert r["outcome"] == "low_balance"                                       # còn 0.02 < minEscrow 0.05


def test_balance_is_drawn_down_across_sessions_in_one_run(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "10")
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.2")
    cli = MultiCLI()
    r = step({}, cli, balance_fn=lambda a: Decimal("1.15"))                    # 0.65 khả dụng -> 3 phiên 0.2
    assert r["opened"] == 3 and r["outcome"] == "opened" and "số dư" in r["reason"]


def test_balance_read_failure_keeps_the_old_behaviour():
    def boom(addr):
        raise RuntimeError("explorer down")

    cli = CLI()
    assert step({}, cli, balance_fn=boom)["outcome"] == "opened"


def test_fee_reserve_is_configurable(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0")
    assert step({}, CLI(), balance_fn=lambda a: Decimal("0.3"))["outcome"] == "opened"
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "-1")
    assert step({}, CLI())["outcome"] == "unconfigured"


def _rich_state(n_ok=30, n_err=3):
    pend = [{"channel": "0x" + f"{i:064x}", "ts": NOW, "network": "testnet", "miner": MINER, "model": "m",
             "model_hash": MH, "ptok": 10, "completion_tokens": 100, "max_flop": "99.5", "settle_tx": "0x" + "ab" * 32}
            for i in range(n_ok)]
    pend += [{"channel": "0x" + f"{1000 + i:064x}", "ts": NOW, "network": "testnet", "miner": M2,
              "error": "miner acknowledgement timed out " * 5} for i in range(n_err)]
    return {fd.KEY: {"day": {"day": "2027-01-15", "escrow": 900.0}, "unknown_until": NOW + 99,
                     "miners": {fd._mkey(MINER): {"wait_until": NOW + 5, "cap": 130.0, "learned_junk": 1}},
                     "gnpt": {MH: 28.0}, "stats": {"paid": 4}, "pending": pend, "last_outcome": "opened"}}


def test_durable_view_round_trips_the_safety_state():
    st = _rich_state(3, 1)
    view = fd.durable_view(st[fd.KEY])
    new = {}
    assert fd.restore(new, json.loads(json.dumps(view)))
    g = new[fd.KEY]
    assert g["day"]["escrow"] == 900.0 and g["unknown_until"] == NOW + 99 and g["gnpt"] == {MH: 28.0}
    assert g["miners"][fd._mkey(MINER)] == {"wait_until": NOW + 5, "cap": 130.0}
    assert [p["channel"] for p in g["pending"]] == [p["channel"] for p in st[fd.KEY]["pending"]]
    assert "settle_tx" not in g["pending"][0] and g["pending"][-1]["error"]


def test_restore_never_overrides_local_state():
    st = {fd.KEY: {"day": {"day": "x", "escrow": 1.0}}}
    assert not fd.restore(st, {"day": {"day": "x", "escrow": 999.0}}) and st[fd.KEY]["day"]["escrow"] == 1.0
    assert not fd.restore({}, "garbage")


def test_durable_view_trims_oldest_ok_pending_but_keeps_errors():
    g = _rich_state(30, 3)[fd.KEY]
    v = fd.durable_view(g, level=3)                                           # bỏ 10 kênh cũ nhất không lỗi
    assert len(v["pending"]) == 23 and sum(1 for p in v["pending"] if p.get("error")) == 3
    assert v["pending"][0]["channel"] == g["pending"][10]["channel"] and "model_hash" not in v["pending"][0]
    assert "stats" not in v


def test_agent_persists_direct_state_to_its_own_kv_key_within_the_limit(monkeypatch):
    writes = []
    monkeypatch.setattr(ac, "kv_set", lambda pk, did, key, val: writes.append((key, val)) or True)
    st = _rich_state(40, 3)
    assert ac.direct_kv_persist(st, KEY)
    assert len(writes) == 1 and writes[0][0] == ac.DIRECT_KV_KEY and len(writes[0][1]) <= ac.KV_VALUE_MAX
    body = ac._kv_open(writes[0][1], KEY)
    assert body["day"]["escrow"] == 900.0 and sum(1 for p in body["pending"] if p.get("error")) == 3
    assert ac.direct_kv_persist(st, KEY) and len(writes) == 1                # không đổi -> không ghi lại
    st[fd.KEY]["day"]["escrow"] = 1000.0
    assert ac.direct_kv_persist(st, KEY) and len(writes) == 2


def test_failed_kv_write_is_retried_next_run(monkeypatch):
    ok = [False]
    monkeypatch.setattr(ac, "kv_set", lambda *a: ok[0])
    st = _rich_state(2, 0)
    assert not ac.direct_kv_persist(st, KEY) and ac.DIRECT_KV_HASH not in st
    ok[0] = True
    assert ac.direct_kv_persist(st, KEY) and st.get(ac.DIRECT_KV_HASH)


def test_agent_restores_direct_state_from_kv_after_cache_loss(monkeypatch):
    sealed = ac._kv_seal(KEY, fd.durable_view(_rich_state(2, 1)[fd.KEY]), ac.DIRECT_KV_KEY)
    monkeypatch.setattr(ac, "kv_get", lambda key: sealed if key == ac.DIRECT_KV_KEY else None)
    st = {}
    assert ac.direct_kv_hydrate(st, KEY) and st[fd.KEY]["day"]["escrow"] == 900.0
    assert len(st[fd.KEY]["pending"]) == 3
    other = Ed25519PrivateKey.from_private_bytes(bytes([1]) * 32)           # bản ký bằng khoá khác -> bỏ
    monkeypatch.setattr(ac, "kv_get", lambda key: ac._kv_seal(other, {"day": {"day": "x", "escrow": 0.0}}))
    st2 = {}
    assert not ac.direct_kv_hydrate(st2, KEY) and fd.KEY not in st2
    monkeypatch.setattr(ac, "kv_get", lambda key: (_ for _ in ()).throw(RuntimeError("down")))
    assert not ac.direct_kv_hydrate({}, KEY)


def test_agent_miner_capacity_matches_other_ss58_prefixes(monkeypatch):
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "Explain optimistic versus pessimistic locking in distributed databases.")
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    cli = CLI()
    monkeypatch.setattr(fd, "_run", cli)
    other_prefix = fg.ss58_encode(bytes([7]) * 32, prefix=0)                  # cùng ví MINER, prefix khác

    class _R:
        status_code = 200
        text = ""

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

        def raise_for_status(self):
            return None

    def get(url, **k):
        if "/api/session-offers" in url:
            return _R({"data": [offer()]})
        if url.endswith("/api/compute-channels"):
            return _R({"data": [{"miner": other_prefix, "capGflopsPerSec": 130}]})
        if "/api/models" in url:
            return _R({"models": []})
        if "/api/accounts/" in url:
            return _R({"balance": str(10 ** 21)})
        return _R({})

    monkeypatch.setattr(ac.requests, "get", get)
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    assert ac.direct_session_step({}, KEY, NOW) == "opened"
    run = cli.sessions()[0]["cmd"]
    ptok = len(run[run.index("--prompt") + 1]) // 4
    assert int(run[run.index("--max-tokens") + 1]) > int(10 * 300 / 28.0) - ptok    # đã dùng cap 130, không phải 10


# --- audit vòng 2 (2026-11-13): CLI 0.4.4 trong image ------------------------------------------------------------

def _dur_offer(seconds, **kw):
    o = offer(**kw)
    o["offer"]["maxDuration"] = str(seconds)
    return o


def test_cli_gets_the_indexer_url_for_offer_discovery():
    cli = CLI()
    step({}, cli, indexer_url="https://testnet.flopscan.io/")
    run = cli.sessions()[0]
    assert run["env"]["FLOP_INDEXER_URL"] == "https://testnet.flopscan.io"
    assert run["cmd"][run["cmd"].index("FLOP_INDEXER_URL") - 1] == "-e"              # chỉ TÊN trên dòng lệnh
    cli2 = CLI()
    step({}, cli2)
    assert "FLOP_INDEXER_URL" not in cli2.sessions()[0]["env"]


def test_session_timeout_covers_the_channel_max_duration():
    cli = CLI()
    step({}, cli, offers=[_dur_offer(600)])
    assert cli.sessions()[0]["timeout"] == 600 + fd.MAXDUR_MARGIN_SEC + fd.DEFAULT_RPC_TIMEOUT_MS // 1000
    cli = CLI()
    step({}, cli, offers=[_dur_offer(120)])
    assert cli.sessions()[0]["timeout"] == fd.DEFAULT_TIMEOUT_SEC + fd.DEFAULT_RPC_TIMEOUT_MS // 1000                  # không thấp hơn cấu hình


def test_a_session_that_cannot_outlive_its_channel_is_not_started():
    cli = CLI()
    r = step({}, cli, offers=[_dur_offer(900)], deadline=NOW + 900.0, clock=lambda: float(NOW))
    assert r["outcome"] == "run_budget" and cli.sessions() == [] and str(900 + fd.MAXDUR_MARGIN_SEC + fd.DEFAULT_RPC_TIMEOUT_MS // 1000) in r["reason"]


def test_a_long_offer_is_skipped_for_a_miner_that_fits(monkeypatch, three_miners):
    def offers_fn(miner, mh):
        return [_dur_offer(900 if miner == MINER else 200, miner=miner, model_hash=mh or MH)]

    cli = MultiCLI()
    r = step({}, cli, offers_fn=offers_fn, deadline=NOW + 900.0, clock=lambda: float(NOW))
    assert MINER not in cli.miners() and r["opened"] >= 1


def test_sizing_uses_the_shortest_offer_duration(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_TOKENS", "1024")
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "Qwen/Qwen3-14B")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    cli = CLI()
    step({}, cli, prompt=LONG, offers=[_dur_offer(600), _dur_offer(60)], miner_cap_fn=lambda m: 130.0)
    run = cli.sessions()[0]
    assert int(run["cmd"][run["cmd"].index("--max-tokens") + 1]) == int(130 * 60 / 28.0) - len(LONG) // 4
    assert run["timeout"] == 600 + fd.MAXDUR_MARGIN_SEC + fd.DEFAULT_RPC_TIMEOUT_MS // 1000                                 # chờ theo offer DÀI nhất


def test_escrow_fits_every_precision_the_miner_offers():
    lo, hi = offer(min_escrow=5 * 10 ** 16), offer(min_escrow=2 * 10 ** 17)
    lo["offer"]["precision"], hi["offer"]["precision"] = 0, 1
    esc, why, mh = fd.choose_escrow([lo, hi], MINER, None, Decimal(100))
    assert esc == "0.2" and mh == MH
    same = offer(min_escrow=2 * 10 ** 17)
    same["offer"]["precision"] = 0
    assert fd.choose_escrow([lo, same], MINER, None, Decimal(100))[0] == "0.05"      # cùng precision: thấp nhất


def test_cli_timeout_marks_the_run_for_orphan_discovery_and_finds_the_channel():
    st, alerts = {}, []
    step(st, CLI(session=(None, "", "")), alerts=alerts)
    assert st[fd.KEY]["orphan_since"] == NOW and mst(st)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "openedAt": (NOW + 5) * 1000},
            {"channelId": CH2, "agent": OTHER, "miner": MINER, "openedAt": (NOW + 5) * 1000},          # ví khác
            {"channelId": "0x" + "ef" * 32, "agent": ADDR, "miner": MINER, "openedAt": (NOW - 3600) * 1000}]  # cũ
    r = step(st, CLI(), now=NOW + 300, own_channels_fn=lambda a: rows, alerts=alerts)
    pend = st[fd.KEY]["pending"]
    assert [p["channel"] for p in pend] == [CH] and pend[0]["error"] and any("mồ côi" in a or "CLI không báo id" in a
                                                                             for a in alerts)
    assert r["outcome"] in ("pending", "hold_unknown")                                 # miner bị chặn tới khi kênh xong
    step(st, CLI(), explorer={CH: paid()}, now=NOW + 600, own_channels_fn=lambda a: rows)
    # Kênh mồ côi đã xong (gỡ luôn khoản giữ của phiên -> miner mở phiên mới ngay; CLI giả trả lại cùng id CH).
    assert [p for p in st[fd.KEY]["pending"] if p.get("error")] == [] and fd._short(CH) in st[fd.KEY]["done"]
    assert tm.load_ledger()["session_cumulative"]["FLOP"] == "0.021"                 # kênh mồ côi PAID -> ghi sổ
    step(st, CLI(), explorer={CH: paid()}, now=NOW + 900, own_channels_fn=lambda a: rows)
    assert [p for p in st[fd.KEY]["pending"] if p.get("error")] == []                # không thêm lại kênh đã xong


def test_orphan_search_stops_after_its_window():
    st = {fd.KEY: {"orphan_since": NOW}}
    seen = []
    step(st, CLI(), now=NOW + fd.ORPHAN_WINDOW_SEC + 1, own_channels_fn=lambda a: seen.append(a) or [])
    assert seen == [] and "orphan_since" not in st[fd.KEY]


def test_orphan_lookup_failure_is_harmless():
    def boom(addr):
        raise RuntimeError("explorer down")

    st = {fd.KEY: {"orphan_since": NOW}}
    assert step(st, CLI(), now=NOW + 300, own_channels_fn=boom)["outcome"] == "opened"


def test_unknown_outcome_message_without_channel_also_starts_orphan_discovery():
    err = json.dumps({"ok": False, "message": "settlement outcome unknown"})
    st = {}
    step(st, CLI(session=(1, "", err)))
    assert st[fd.KEY]["orphan_since"] == NOW


def test_ledger_write_failure_keeps_the_channel_pending(monkeypatch):
    st = {}
    step(st, CLI())
    real, broken = tm._save_ledger, [True]
    monkeypatch.setattr(tm, "_save_ledger", lambda state, path=None: False if broken[0] else real(state, path))
    other = (0, json.dumps({"ok": True, "channel": CH2}), "")
    r = step(st, CLI(session=other), explorer={CH: paid()}, now=NOW + 300)
    assert r["booked"] == 0 and any(p["channel"] == CH for p in st[fd.KEY]["pending"])
    broken[0] = False
    step(st, CLI(session=other), explorer={CH: paid()}, now=NOW + 600)
    assert all(p["channel"] != CH for p in st[fd.KEY]["pending"])


def test_record_direct_spend_reports_a_failed_save(monkeypatch):
    monkeypatch.setattr(tm, "_save_ledger", lambda state, path=None: False)
    assert tm.record_direct_spend("1.5", "m", CH)["outcome"] == "save_failed"


def test_channels_missing_from_the_explorer_for_two_days_are_dropped_with_an_alert():
    st, alerts = {}, []
    step(st, CLI())
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), now=NOW + 3600)  # 404 một giờ: vẫn giữ
    assert any(p["channel"] == CH for p in st[fd.KEY]["pending"])
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), now=NOW + fd.MISSING_DROP_SEC + 1,
         alerts=alerts)
    assert all(p["channel"] != CH for p in st[fd.KEY]["pending"])
    assert st[fd.KEY]["stats"]["missing"] == 1 and any("không có trên explorer" in a for a in alerts)


def test_open_channels_are_never_dropped_by_age():
    st = {}
    step(st, CLI())
    still_open = {"agent": ADDR, "status": "open", "paymentStatus": "LOCKED", "observationHead": "finalized"}
    step(st, CLI(), explorer={CH: still_open}, now=NOW + fd.MISSING_DROP_SEC + 1)
    assert any(p["channel"] == CH for p in st[fd.KEY]["pending"])


def test_direct_deadline_defaults_and_clamps(monkeypatch):
    monkeypatch.setattr(ac, "_RUN_STARTED", 1000.0)
    monkeypatch.delenv("FLOP_DIRECT_RUN_BUDGET_SEC", raising=False)
    assert ac.direct_deadline() == 2020.0
    monkeypatch.setenv("FLOP_DIRECT_RUN_BUDGET_SEC", "2400")
    assert ac.direct_deadline() == 3400.0
    monkeypatch.setenv("FLOP_DIRECT_RUN_BUDGET_SEC", "2700")              # phiên 2100 s + biên vừa lượt
    assert ac.direct_deadline() == 3700.0 and ac.DIRECT_BUDGET_MAX_SEC == 7200.0
    monkeypatch.setenv("FLOP_DIRECT_RUN_BUDGET_SEC", "9000")
    assert ac.direct_deadline() == 1000.0 + ac.DIRECT_BUDGET_MAX_SEC
    monkeypatch.setattr(ac, "_RUN_STARTED", None)
    assert ac.direct_deadline() == float("inf")


def test_the_job_outlives_the_longest_direct_step():
    # Job bị GitHub giết giữa phiên = cọc kẹt: luôn chừa >= 15 phút sau hạn bước mua trực tiếp.
    y = open(os.path.join(os.path.dirname(os.path.abspath(ac.__file__)), ".github", "workflows", "agent_cron.yml"), encoding="utf-8").read()
    longest = max(int(x) for x in re.findall(r"^    timeout-minutes: (?:\$\{\{ fromJSON\(vars\.FLOP_RUN_TIMEOUT_MIN \|\| ')?(\d+)", y, re.M))
    assert longest * 60 >= ac.DIRECT_BUDGET_MAX_SEC + 15 * 60


def test_agent_filters_expired_offers_and_passes_the_indexer(monkeypatch):
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "q1")
    cli = CLI()
    monkeypatch.setattr(fd, "_run", cli)
    seen = []
    expired = offer(min_escrow=1)
    expired["offer"]["expiry"] = "100"
    live = offer(min_escrow=5 * 10 ** 16)
    live["offer"]["expiry"] = "99999999"

    class _R:
        status_code = 200
        text = ""

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

        def raise_for_status(self):
            return None

    def get(url, **k):
        seen.append((url, dict(k.get("params") or {})))
        if url.endswith("/api/stats"):
            return _R({"latestBlockNumber": 5000})
        if "/api/session-offers" in url:
            return _R({"data": [expired, live]})
        return _R({})

    monkeypatch.setattr(ac.requests, "get", get)
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    assert ac.direct_session_step({}, KEY, NOW) == "opened"
    offer_q = [p for u, p in seen if "/api/session-offers" in u][0]
    assert offer_q["minExpiry"] == "5001"
    run = cli.sessions()[0]
    assert Decimal(run["cmd"][run["cmd"].index("--max-flop") + 1]) >= Decimal("0.05")  # không theo offer hết hạn
    assert run["env"]["FLOP_INDEXER_URL"] == "https://mailbox.testnet.flop.network"  # FLOPScan 404 session-offers


# --- audit vòng 3: settle cưỡng bức, đối soát khi tắt, đổi mạng -----------------------------------------------------

class FinCLI(CLI):
    """CLI giả có lệnh `channel finalize`."""

    def __init__(self, fin=(0, json.dumps({"ok": True, "channel_id": CH, "tx_hash": "0x" + "aa" * 32}), ""), **kw):
        super().__init__(**kw)
        self.fin = fin

    def __call__(self, cmd, env, timeout):
        if "finalize" in cmd:
            self.calls.append({"cmd": list(cmd), "env": dict(env), "timeout": timeout})
            return self.fin
        return super().__call__(cmd, env, timeout)

    def finalizes(self):
        return [c for c in self.calls if "finalize" in c["cmd"]]


FORCED = (0, json.dumps({"ok": True, "channel": CH, "cooperative": False, "completion_tokens": "2"}), "")
OTHER_SESSION = (0, json.dumps({"ok": True, "channel": CH2}), "")
STILL_OPEN = {"agent": ADDR, "status": "open", "paymentStatus": "LOCKED", "observationHead": "finalized"}


def test_force_settled_session_is_finalized_after_the_challenge_window():
    st, alerts = {}, []
    step(st, CLI(session=FORCED))
    assert st[fd.KEY]["pending"][0]["force"] is True
    cli = FinCLI(session=OTHER_SESSION)
    step(st, cli, explorer={CH: STILL_OPEN}, now=NOW + 7 * 3600, alerts=alerts)
    assert cli.finalizes() == [] and not any(CH[:18] in a for a in alerts)            # chờ 7 ngày là bình thường
    cli = FinCLI(session=OTHER_SESSION)
    t = NOW + fd.FINALIZE_AFTER_SEC + 1
    step(st, cli, explorer={CH: STILL_OPEN}, now=t)
    fin = cli.finalizes()
    c = fin[0]["cmd"]
    assert len(fin) == 1 and c[-1] == CH and c[len(c) - 1 - c[::-1].index("--network") + 1] == "testnet"
    rec = [p for p in st[fd.KEY]["pending"] if p["channel"] == CH][0]
    assert rec["fin_tries"] == 1 and rec["fin_tx"].startswith("0xaa")
    cli = FinCLI(session=OTHER_SESSION)
    step(st, cli, explorer={CH: STILL_OPEN}, now=t + 3600)
    assert cli.finalizes() == []                                                        # mỗi ngày một lần
    step(st, FinCLI(session=OTHER_SESSION), explorer={CH: paid()}, now=t + 7200)
    assert all(p["channel"] != CH for p in st[fd.KEY]["pending"])
    assert tm.load_ledger()["session_cumulative"]["FLOP"] == "0.021"                    # PAID sau finalize -> ghi sổ


def test_finalize_gives_up_after_three_failures_with_an_alert():
    st, alerts = {}, []
    step(st, CLI(session=FORCED))
    bad = (1, "", json.dumps({"ok": False, "message": "ChallengeWindowOpen"}))
    t = NOW + fd.FINALIZE_AFTER_SEC + 1
    for i in range(4):
        cli = FinCLI(fin=bad, session=OTHER_SESSION)
        step(st, cli, explorer={CH: STILL_OPEN}, now=t + i * fd.FINALIZE_RETRY_SEC, alerts=alerts)
        assert len(cli.finalizes()) == (1 if i < 3 else 0)
    assert sum(1 for a in alerts if "finalize" in a) == 1


def test_disabled_agent_still_books_channels_left_pending(monkeypatch):
    st = {}
    step(st, CLI())
    monkeypatch.setenv("FLOP_DIRECT_ENABLED", "off")
    cli = CLI()
    r = step(st, cli, explorer={CH: paid()}, now=NOW + 300)
    assert r["outcome"] == "off" and r["booked"] == 1 and cli.calls == [] and st[fd.KEY]["pending"] == []
    assert step(st, CLI(), now=NOW + 600)["outcome"] == "off"


def test_bad_config_or_denied_miners_still_reconcile(monkeypatch):
    st = {}
    step(st, CLI())
    monkeypatch.setenv("FLOP_DIRECT_VIA", "nonsense")
    r = step(st, CLI(), explorer={CH: paid()}, now=NOW + 300)
    assert r["outcome"] == "unconfigured" and r["booked"] == 1
    monkeypatch.setenv("FLOP_DIRECT_VIA", "offer")
    st2 = {}
    step(st2, CLI(session=OTHER_SESSION))
    monkeypatch.setenv("FLOP_DIRECT_DENY_MINERS", MINER)
    r = step(st2, CLI(), explorer={CH2: paid()}, now=NOW + 300)
    assert r["outcome"] == "refused" and r["booked"] == 1


def test_channels_of_the_other_network_are_dropped_without_lookup():
    st = {}
    step(st, CLI(), network="devnet")
    seen = []
    explorer = type("E", (), {"get": lambda self, c: seen.append(c) or None})()
    step(st, CLI(session=OTHER_SESSION), explorer=explorer, now=NOW + 300)
    assert CH not in seen and all(p["channel"] != CH for p in st[fd.KEY]["pending"])
    assert st[fd.KEY]["stats"]["other_network"] == 1


def test_learned_capacity_survives_an_early_stop():
    st = {}
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH, "completion_tokens": "2"}), "")))
    st[fd.KEY]["wait_until"] = NOW + 99999                                              # chốt chung dừng sớm
    step(st, CLI(), explorer={CH: {**paid(), "capGflopsPerSec": 77}}, now=NOW + 300)
    assert mst(st)["cap"] == 77.0


def test_agent_reconciles_while_disabled(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_ENABLED", "off")
    called = []
    monkeypatch.setattr(fd, "run_step", lambda state, **kw: called.append(1) or {"outcome": "off", "opened": 0})
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    assert ac.direct_session_step({}, KEY, NOW) == "off" and called == []
    assert ac.direct_session_step({fd.KEY: {"pending": [{"channel": CH}]}}, KEY, NOW) == "off" and called == [1]


# --- audit vòng 4: "settled mà chưa PAID" không phải hoàn tiền; finalize không gọi lại ---------------------------------

POSTED = {"agent": ADDR, "status": "settled", "paymentStatus": "LOCKED", "observationHead": "finalized"}


@pytest.mark.parametrize("info,kind", [
    ({"agent": ADDR, "status": "timedout", "paymentStatus": "REFUNDED", "observationHead": "finalized"}, "refunded"),
    ({"agent": ADDR, "status": "settled", "paymentStatus": "REFUNDED", "observationHead": "finalized"}, "refunded"),
    ({"agent": ADDR, "status": "expired", "paymentStatus": "LOCKED", "observationHead": "finalized"}, "refunded"),
    (POSTED, "posted"),
    ({**POSTED, "status": "closed"}, "posted"),
    ({**POSTED, "observationHead": "best"}, "open"),
    ({"agent": ADDR, "status": "open", "paymentStatus": "LOCKED", "observationHead": "finalized"}, "open"),
])
def test_only_explicit_refunds_are_refunds(info, kind):
    assert fd.classify_channel(info, ADDR)[0] == kind


def test_settled_but_unpaid_channel_is_kept_and_finalized_later():
    st, alerts = {}, []
    step(st, CLI())                                                               # phiên thường (không cờ cưỡng bức)
    step(st, CLI(session=OTHER_SESSION), explorer={CH: POSTED}, now=NOW + 7 * 3600, alerts=alerts)
    rec = [p for p in st[fd.KEY]["pending"] if p["channel"] == CH][0]
    assert rec["force"] is True and "refunded" not in (st[fd.KEY].get("stats") or {})
    assert not any(CH[:18] in a for a in alerts)                                  # không báo "kẹt" sau 6 giờ
    cli = FinCLI(session=OTHER_SESSION)
    step(st, cli, explorer={CH: POSTED}, now=NOW + fd.FINALIZE_AFTER_SEC + 1)
    assert len(cli.finalizes()) == 1


def test_successful_finalize_is_not_repeated_and_a_slow_explorer_alerts_once():
    st, alerts = {}, []
    step(st, CLI(session=FORCED))
    t = NOW + fd.FINALIZE_AFTER_SEC + 1
    step(st, FinCLI(session=OTHER_SESSION), explorer={CH: POSTED}, now=t)
    calls = 0
    for i in range(1, 6):
        cli = FinCLI(session=OTHER_SESSION)
        step(st, cli, explorer={CH: POSTED}, now=t + i * fd.FINALIZE_RETRY_SEC, alerts=alerts)
        calls += len(cli.finalizes())
    assert calls == 0                                                              # đã có tx: không gọi lại
    assert sum(1 for a in alerts if "đã finalize" in a) == 1
    assert not any("thất bại" in a for a in alerts)


def test_finalize_tx_survives_the_kv_round_trip():
    g = {"pending": [{"channel": CH, "ts": NOW, "network": "testnet", "miner": MINER, "force": True,
                      "fin_tries": 1, "fin_at": NOW, "fin_tx": "0x" + "aa" * 32, "fin_alerted": NOW}]}
    new = {}
    assert fd.restore(new, json.loads(json.dumps(fd.durable_view(g, level=1))))
    p = new[fd.KEY]["pending"][0]
    assert p["fin_tx"] == "0x" + "aa" * 32 and p["force"] is True and p["fin_alerted"] == NOW


# --- số dư: ví mất CẢ escrow (1% phí kiểm toán không về ví) ---------------------------------------------------------

def test_cooperative_settlement_deducts_the_whole_escrow_from_the_balance():
    tm.credit("100")
    st = {}
    step(st, CLI())
    info = {**paid(miner_paid=99 * 10 ** 15, burned=0), "escrow": str(10 ** 17), "cooperative": True}
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), explorer={CH: info}, now=NOW + 300)
    led = tm.load_ledger()
    assert led["balances"]["FLOP"] == "99.9"                    # trừ escrow 0.1, không phải 0.099
    assert led["session_cumulative"]["FLOP"] == "0.099"         # thước đo airdrop = số chain ghi cho ví
    assert led["direct_count"]["FLOP"] == 1 and led["entries"][-1]["escrow"] == "0.1"


def test_force_settlement_deducts_only_what_was_paid():
    tm.credit("100")
    st = {}
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH, "cooperative": False}), "")))
    info = {**paid(miner_paid=3 * 10 ** 15, burned=0), "escrow": str(10 ** 17), "cooperative": False}
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), explorer={CH: info}, now=NOW + 300)
    assert tm.load_ledger()["balances"]["FLOP"] == "99.997"


def test_record_direct_spend_without_escrow_keeps_the_old_behaviour():
    tm.credit("10")
    tm.record_direct_spend("1.5", "inference-session direct m", CH)
    assert tm.load_ledger()["balances"]["FLOP"] == "8.5"


def test_balance_line_accounts_for_pending_direct_escrow():
    st = {fd.KEY: {"pending": [{"channel": CH, "network": "testnet", "max_flop": "100"}]}}
    assert "⚠️" not in ac.balance_line(st, Decimal("900"), "1000")                   # 100 đang khoá trong kênh
    assert "100 escrow" in ac.balance_line(st, Decimal("900"), "1000")
    assert "⚠️ lệch 25" in ac.balance_line(st, Decimal("925"), "1000")              # faucet nạp mà sổ thiếu
    assert "⚠️" in ac.balance_line({}, Decimal("998.5"), "1000")
    assert "⚠️" not in ac.balance_line({}, Decimal("998.5"), "1000", direct_count=200)   # phí mở 200 kênh


# --- bộ canh chi thật cho mua trực tiếp ------------------------------------------------------------------------------

def test_settled_counts_paid_channels_even_without_booking():
    st = {}
    step(st, CLI(), network="devnet", book=False)
    r = step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), explorer={CH: paid()},
             network="devnet", book=False, now=NOW + 300)
    assert r["settled"] == 1 and r["booked"] == 0


def test_agent_alerts_when_direct_buying_stalls(monkeypatch):
    sent = []
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or True)
    st = {}
    for i in range(6):
        ac._DIRECT_LAST = ({"outcome": "low_balance", "settled": 0, "reason": "hết FLOP", "balance": 0.2},
                           "testnet", "https://testnet.flopscan.io")
        ac.direct_watchdog_step(st, NOW + i * 300)
    assert len(sent) == 1 and "MUA TRỰC TIẾP (testnet)" in sent[0] and ac._DIRECT_LAST is None
    ac.direct_watchdog_step(st, NOW + 9999)                                 # lượt không chạy bước direct: bỏ qua
    assert len(sent) == 1


def test_agent_direct_watchdog_is_quiet_when_disabled(monkeypatch):
    sent = []
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or True)
    monkeypatch.setenv("FLOP_DIRECT_ENABLED", "off")
    st = {}
    for i in range(10):
        ac._DIRECT_LAST = ({"outcome": "off"}, "testnet", "")
        ac.direct_watchdog_step(st, NOW + i * 300)
    assert sent == [] and not st.get("real_spend_watch_direct")


def test_direct_session_step_hands_its_result_to_the_watchdog(monkeypatch):
    monkeypatch.setattr(fd, "run_step", lambda state, **kw: {"outcome": "no_offer", "opened": 0, "settled": 0})
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "kv_get", lambda *a, **k: None)
    ac._DIRECT_LAST = None
    ac.direct_session_step({}, KEY, NOW)
    assert ac._DIRECT_LAST and ac._DIRECT_LAST[0]["outcome"] == "no_offer" and ac._DIRECT_LAST[1] == "testnet"


# --- kênh mồ côi: giữ escrow cho cổng gateway tới khi tìm ra kênh ----------------------------------------------------

def test_cli_timeout_holds_escrow_until_the_orphan_is_found():
    st = {}
    step(st, CLI(session=(None, "", "")))
    held = st[fd.KEY]["unknown_escrow"]
    assert len(held) == 1 and held[0][1] == "testnet" and Decimal(held[0][2]) > 0
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "openedAt": (NOW + 5) * 1000, "escrow": str(4 * 10 ** 16)}]
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), now=NOW + 300,
         own_channels_fn=lambda a: rows)
    rec = [p for p in st[fd.KEY]["pending"] if p["channel"] == CH][0]
    assert rec["max_flop"] == "0.04" and st[fd.KEY]["unknown_escrow"] == []   # escrow thật thay khoản giữ


def test_orphan_hold_is_dropped_with_the_search_window():
    st = {}
    step(st, CLI(session=(None, "", "")))
    step(st, CLI(), now=NOW + fd.ORPHAN_WINDOW_SEC + 1, own_channels_fn=lambda a: [])
    assert "unknown_escrow" not in st[fd.KEY] and "orphan_since" not in st[fd.KEY]


# --- kênh bị hoàn trả phần giữ trong trần ngày ------------------------------------------------------------------------

REFUNDED = {"agent": ADDR, "status": "timedout", "paymentStatus": "REFUNDED", "observationHead": "finalized",
            "minerPaid": "0", "burned": "0"}
REFUND_ERR = (1, "", json.dumps({"ok": False, "code": "SESSION_FAILED", "channel": CH,
                                 "message": "channel refunded: verified work cannot settle within its calibrated lifetime"}))


def test_refunded_channel_gives_its_escrow_back_to_the_daily_cap(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "0.12")
    st = {}
    step(st, CLI(session=REFUND_ERR))
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(0.05)
    assert [p.get("max_flop") for p in st[fd.KEY]["pending"]] == ["0.05"]       # bản ghi lỗi giữ escrow
    for v in st[fd.KEY]["miners"].values():
        v["wait_until"] = 0
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), explorer={CH: REFUNDED}, now=NOW + 300)
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(0.05)                   # trả 0.05 của kênh hoàn, giữ 0.05 mới


def test_twenty_refunds_no_longer_burn_the_day(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "0.2")
    st, opened, t = {}, 0, NOW
    for i in range(20):
        cid = "0x" + f"{i + 1:064x}"
        err = (1, "", json.dumps({"ok": False, "channel": cid, "message": "channel refunded: verified work"}))
        prev = "0x" + f"{i:064x}"
        for v in (st.get(fd.KEY) or {}).get("miners", {}).values():
            v["wait_until"] = 0
        r = step(st, CLI(session=err), explorer={prev: REFUNDED}, now=t)
        opened += 1 if r["outcome"] == "error" else 0
        t += 300
    assert opened == 20                                                          # trước: dừng sau 4 lần (0.2 / 0.05)


def test_refund_of_a_channel_opened_yesterday_does_not_touch_today(monkeypatch):
    st = {}
    step(st, CLI(session=REFUND_ERR))
    st[fd.KEY]["day"] = {"day": "x", "escrow": 0.05}
    tomorrow = NOW + 86400
    for v in st[fd.KEY]["miners"].values():
        v["wait_until"] = 0
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), explorer={CH: REFUNDED}, now=tomorrow)
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(0.05)                   # chỉ phiên mới hôm nay


def test_pending_escrow_survives_the_trimmed_kv_view():
    g = {"pending": [{"channel": CH, "ts": NOW, "network": "testnet", "miner": MINER, "max_flop": "99.5",
                      "model_hash": MH, "ptok": 10}]}
    v = fd.durable_view(g, level=1)
    assert v["pending"][0]["max_flop"] == "99.5" and "model_hash" not in v["pending"][0]


# --- gửi Telegram lỗi thì lượt sau báo lại -------------------------------------------------------------------------

def test_failed_alert_is_retried_next_run(monkeypatch):
    sent, ok = [], [False]
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or ok[0])
    st = {}

    def run(i):
        ac._DIRECT_LAST = ({"outcome": "low_balance", "settled": 0, "reason": "hết FLOP"}, "testnet", "")
        ac.direct_watchdog_step(st, NOW + i * 300)

    for i in range(6):
        run(i)
    assert len(sent) == 1 and not st["real_spend_watch_direct"].get("alerted_ts")   # gửi lỗi: chưa coi là đã báo
    ok[0] = True
    run(6)
    assert len(sent) == 2 and st["real_spend_watch_direct"]["alerted_ts"] == NOW + 6 * 300
    run(7)
    assert len(sent) == 2                                                             # đã báo: chờ realert


def test_unmark_alert_restores_the_previous_mark():
    import flop_watchdog as wd
    st = {wd.DIRECT_KEY: {"misses": 9, "alerted_ts": 500}}
    wd.unmark_alert(st, wd.DIRECT_KEY, 100)
    assert st[wd.DIRECT_KEY] == {"misses": 9, "alerted_ts": 100}
    wd.unmark_alert(st, wd.DIRECT_KEY, None)
    assert "alerted_ts" not in st[wd.DIRECT_KEY]


# --- cửa sổ tìm kênh mồ côi gia hạn theo lần ngắt GẦN NHẤT ------------------------------------------------------------

def test_a_later_cli_cut_extends_the_orphan_search():
    st = {}
    step(st, CLI(session=(None, "", "")))                                      # ngắt lần 1 (t0)
    for v in st[fd.KEY]["miners"].values():
        v["unknown_until"] = 0
    later = NOW + fd.ORPHAN_WINDOW_SEC - 3600
    step(st, CLI(session=(None, "", "")), now=later, own_channels_fn=lambda a: [])   # ngắt lần 2, gần hết cửa sổ
    assert len(st[fd.KEY]["unknown_escrow"]) == 2
    t = NOW + fd.ORPHAN_WINDOW_SEC + 3600                                      # cửa sổ của lần 1 đã qua
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "openedAt": later * 1000, "escrow": str(5 * 10 ** 16)}]
    for v in st[fd.KEY]["miners"].values():
        v["unknown_until"] = 0
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), "")), now=t, own_channels_fn=lambda a: rows)
    g = st[fd.KEY]
    assert any(p["channel"] == CH for p in g["pending"])                       # kênh của lần ngắt 2 vẫn được tìm ra
    assert g.get("orphan_since") and len(g["unknown_escrow"]) == 0             # khoản giữ lần 1 hết hạn; lần 2 đã khớp


def test_an_unfound_hold_expires_with_an_alert():
    st, alerts = {}, []
    step(st, CLI(session=(None, "", "")))
    step(st, CLI(), now=NOW + fd.ORPHAN_WINDOW_SEC + 1, own_channels_fn=lambda a: [], alerts=alerts)
    assert not st[fd.KEY].get("unknown_escrow") and "orphan_since" not in st[fd.KEY]
    assert any("không tìm thấy kênh" in a for a in alerts)


# --- H1: lượt bị giết GIỮA phiên không được quên kênh / trần ngày ------------------------------------------------------

class SeqCLI(CLI):
    """CLI giả trả lần lượt từng kết quả phiên; một phần tử là ngoại lệ thì NÉM nó (runner chết giữa phiên)."""

    def __init__(self, results):
        super().__init__()
        self.results = list(results)

    def __call__(self, cmd, env, timeout):
        if "keys" in cmd and "import" in cmd:
            return super().__call__(cmd, env, timeout)
        self.calls.append({"cmd": list(cmd), "env": dict(env), "timeout": timeout})
        r = self.results.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r


def test_checkpoint_runs_before_every_cli_session_with_the_attempt_mark(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "2")
    st, snaps = {}, []
    ok1 = (0, json.dumps({"ok": True, "channel": CH}), "")
    ok2 = (0, json.dumps({"ok": True, "channel": CH2}), "")
    step(st, SeqCLI([ok1, ok2]), checkpoint=lambda: snaps.append(json.loads(json.dumps(st[fd.KEY]))))
    before = [s for s in snaps if s.get("attempt")]
    assert len(before) == 2                                                     # một mốc trước MỖI phiên
    assert before[0]["attempt"]["miner"] == MINER and before[0]["day"]["escrow"] == pytest.approx(0.05)
    assert [p["channel"] for p in before[1]["pending"]] == [CH]                 # kênh phiên 1 đã xuống đĩa trước phiên 2
    assert "attempt" not in st[fd.KEY]                                          # phiên xong: không còn mốc


def test_a_run_killed_mid_session_is_recovered_as_an_unknown_outcome(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "2")
    st, snaps = {}, []
    ok1 = (0, json.dumps({"ok": True, "channel": CH}), "")
    with pytest.raises(RuntimeError):
        step(st, SeqCLI([ok1, RuntimeError("runner chết giữa phiên 2")]),
             checkpoint=lambda: snaps.append(json.loads(json.dumps(st[fd.KEY]))))
    disk = snaps[-1]                                                            # thứ duy nhất còn lại trên đĩa
    assert [p["channel"] for p in disk["pending"]] == [CH]                      # phiên 1 không bị quên
    assert disk["day"]["escrow"] == pytest.approx(0.1)                          # trần ngày giữ cả phiên 2
    assert fd.durable_view(disk)["attempt"]["escrow"] == "0.05"                 # đi cả lên KV
    a_ts = disk["attempt"]["ts"]
    rows = [{"channelId": CH2, "agent": ADDR, "miner": MINER, "openedAt": (a_ts + 8) * 1000,
             "escrow": str(5 * 10 ** 16)}]
    st2, alerts, cli = {fd.KEY: disk}, [], CLI()
    step(st2, cli, now=NOW + 300, own_channels_fn=lambda a: rows, alerts=alerts)
    g = st2[fd.KEY]
    assert "attempt" not in g and any("NGẮT giữa phiên" in a for a in alerts)
    assert {p["channel"] for p in g["pending"]} == {CH, CH2}                    # kênh của phiên bị ngắt được tìm ra
    assert g["unknown_escrow"] == [] and mst(st2)["unknown_until"] == a_ts + fd.UNKNOWN_HOLD_SEC
    assert cli.sessions() == []                                                 # miner đó bị giữ, không mua tiếp


def test_agent_saves_direct_state_when_the_step_raises(monkeypatch):
    sent = {}
    monkeypatch.setattr(ac, "kv_set", lambda pk, did, k, v: sent.update({k: v}) or True)
    monkeypatch.setattr(ac, "kv_get", lambda *a, **k: None)

    def dying(state, **kw):
        state[fd.KEY] = {"attempt": {"ts": NOW, "miner": MINER, "escrow": "1", "network": "testnet"}}
        kw["checkpoint"]()
        raise RuntimeError("boom")

    monkeypatch.setattr(fd, "run_step", dying)
    assert ac.direct_session_step({}, KEY, NOW) == "error"
    assert ac.load_state()[fd.KEY]["attempt"]["miner"] == MINER
    assert ac._kv_open(sent[ac.DIRECT_KV_KEY], KEY)["attempt"]["escrow"] == "1"  # checkpoint đẩy cả KV


# --- H4: CLI thoát lỗi KHÔNG kèm JSON = không rõ kết quả ----------------------------------------------------------------

@pytest.mark.parametrize("session", [(137, "", "Killed"), (1, "", "Segmentation fault"), (1, "", "")])
def test_non_json_failure_starts_orphan_discovery(session):
    st, alerts = {}, []
    r = step(st, CLI(session=session), alerts=alerts)
    g = st[fd.KEY]
    assert r["outcome"] == "unknown_outcome" and g["orphan_since"] == NOW
    assert len(g["unknown_escrow"]) == 1 and g["unknown_escrow"][0][3] == MINER
    assert mst(st)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC and alerts
    assert g["day"]["escrow"] == pytest.approx(0.05)                            # không trả lại phần giữ


def test_docker_that_never_started_the_container_is_a_clean_refusal():
    st = {}
    r = step(st, CLI(session=(125, "", "docker: Error response from daemon: Conflict.")))
    g = st[fd.KEY]
    assert r["outcome"] == "error" and "orphan_since" not in g and not g.get("unknown_escrow")
    assert g["day"]["escrow"] == 0.0


def test_unknown_option_without_json_is_still_unsupported():
    st = {}
    r = step(st, CLI(session=(1, "", "error: unknown option '--via'")))
    assert r["outcome"] == "unsupported" and "orphan_since" not in st[fd.KEY]
    assert st[fd.KEY]["day"]["escrow"] == 0.0


# --- H2: không nhặt lại kênh đã ghi sổ, không ghi sổ hai lần -----------------------------------------------------------

def _ch(i):
    import hashlib
    return "0x" + hashlib.sha256(f"ch-{i}".encode()).hexdigest()


def test_orphan_search_only_adopts_the_cut_sessions_channel():
    st = {}
    step(st, CLI(session=(None, "", "")))                                       # ngắt lúc NOW, miner MINER
    later = [{"channelId": _ch(i), "agent": ADDR, "miner": MINER, "openedAt": (NOW + 7 * 3600 + i * 300) * 1000}
             for i in range(60)]                                                 # phiên SAU đó (đã ghi sổ, rời `done`)
    other = [{"channelId": _ch(100), "agent": ADDR, "miner": OTHER, "openedAt": (NOW + 10) * 1000}]
    alerts = []
    step(st, CLI(), now=NOW + 12 * 3600, own_channels_fn=lambda a: later + other, alerts=alerts)
    def orphans():
        return [p["channel"] for p in st[fd.KEY].get("pending") or [] if "mồ côi" in str(p.get("error"))]

    assert orphans() == [] and len(st[fd.KEY]["unknown_escrow"]) == 1
    assert not any("tìm thấy kênh" in a for a in alerts)
    mine = [{"channelId": _ch(200), "agent": ADDR, "miner": MINER, "openedAt": (NOW + 15) * 1000}]
    step(st, CLI(), now=NOW + 12 * 3600 + 300, own_channels_fn=lambda a: later + other + mine)
    assert orphans() == [_ch(200)] and st[fd.KEY]["unknown_escrow"] == []


def test_legacy_three_field_hold_still_matches_near_its_run():
    st = {fd.KEY: {"orphan_since": NOW, "orphan_last": NOW, "unknown_escrow": [[NOW, "testnet", "0.05"]]}}
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "openedAt": (NOW + 600) * 1000},
            {"channelId": CH2, "agent": ADDR, "miner": MINER, "openedAt": (NOW + 6 * 3600) * 1000}]
    step(st, CLI(session=(0, json.dumps({"ok": True, "channel": "0x" + "99" * 32}), "")), now=NOW + 300,
         own_channels_fn=lambda a: rows)
    chans = [p["channel"] for p in st[fd.KEY]["pending"]]
    assert CH in chans and CH2 not in chans


def test_direct_dedupe_survives_heavy_gateway_traffic():
    assert tm.record_direct_spend("1", "m", CH)["outcome"] == "direct_settled"
    for j in range(tm.GATEWAY_REFS_KEEP + 50):                                  # biên nhận gateway xen giữa
        tm.record_gateway_spend("0.5", "inference-session gateway m", f"req-{j}", log=lambda m: None)
    assert tm.record_direct_spend("1", "m", CH)["outcome"] == "duplicate"
    assert tm.record_direct_spend("1", "m", "0x" + CH[2:].upper())["outcome"] == "duplicate"   # hoa/thường


def test_direct_dedupe_still_reads_hashes_written_by_older_ledgers():
    import hashlib
    old = hashlib.sha256(f"direct:{CH}".encode()).hexdigest()[:16]
    tm.save_ledger({"balances": {"FLOP": "5"}, "entries": [], "gateway_refs": [old]})
    assert tm.record_direct_spend("1", "m", CH)["outcome"] == "duplicate"


def test_direct_refs_fit_the_signed_kv_ledger(monkeypatch):
    for i in range(tm.DIRECT_REFS_KEEP + 20):
        tm.record_direct_spend("1", "inference-session direct some/model-name-14B", _ch(i), escrow="1.01",
                               log=lambda m: None)
    for j in range(tm.GATEWAY_REFS_KEEP + 20):
        tm.record_gateway_spend("0.5", "inference-session gateway some/model", f"req-{j}", log=lambda m: None)
    sent = {}
    monkeypatch.setattr(ac, "kv_set", lambda pk, did, k, v: sent.update({k: v}) or True)
    ac.persist_ledger_to_kv(KEY, "did")
    raw = sent["token_ledger_testnet"]
    body = ac._kv_open(raw, KEY)
    assert len(raw) <= ac.KV_VALUE_MAX
    assert len(body["direct_refs"]) == tm.DIRECT_REFS_KEEP and len(body["gateway_refs"]) == tm.GATEWAY_REFS_KEEP


# --- H3: bản KV MỚI hơn thắng state.json cũ (lưu cache lỗi một lượt) ---------------------------------------------------

def _kv(monkeypatch):
    kv = {}
    monkeypatch.setattr(ac, "kv_set", lambda pk, did, k, v: kv.update({k: v}) or True)
    monkeypatch.setattr(ac, "kv_get", lambda k: kv.get(k))
    return kv


def test_kv_persist_bumps_rev_only_when_the_content_changes(monkeypatch):
    kv = _kv(monkeypatch)
    st = {fd.KEY: {"day": {"day": "d", "escrow": 1.0}, "pending": []}}
    assert ac.direct_kv_persist(st, KEY) and st[fd.KEY]["rev"] == 1
    writes = dict(kv)
    assert ac.direct_kv_persist(st, KEY) and st[fd.KEY]["rev"] == 1 and kv == writes   # không đổi: không ghi lại
    st[fd.KEY]["day"] = {"day": "d", "escrow": 2.0}
    ac.direct_kv_persist(st, KEY)
    assert st[fd.KEY]["rev"] == 2 and ac._kv_open(kv[ac.DIRECT_KV_KEY], KEY)["rev"] == 2


def test_newer_kv_copy_beats_a_stale_state_json(monkeypatch):
    _kv(monkeypatch)
    newer = {fd.KEY: {"rev": 7, "day": {"day": "d", "escrow": 9.0}, "done": [fd._short(CH2)],
                      "pending": [{"channel": CH, "ts": NOW, "network": "testnet", "miner": MINER}],
                      "attempt": {"ts": NOW, "miner": MINER, "escrow": "1", "network": "testnet"}}}
    ac.direct_kv_persist(newer, KEY)                               # lượt N: KV ghi được (rev 8), cache thì lỗi
    gone = "0x" + "77" * 32
    stale = {fd.KEY: {"rev": 5, "day": {"day": "d", "escrow": 1.0},
                      "pending": [{"channel": CH2, "ts": NOW}, {"channel": gone, "ts": NOW}]}}   # cache lượt N-1
    assert ac.direct_kv_hydrate(stale, KEY)
    g = stale[fd.KEY]
    assert g["rev"] == 8 and g["day"]["escrow"] == 9.0 and g["attempt"]["miner"] == MINER
    assert [p["channel"] for p in g["pending"]] == [CH, gone]       # CH2 đã xong ở lượt N; `gone` KV không có -> giữ
    older = {fd.KEY: {"rev": 99, "day": {"day": "d", "escrow": 3.0}, "pending": []}}
    assert not ac.direct_kv_hydrate(older, KEY) and older[fd.KEY]["day"]["escrow"] == 3.0   # local mới hơn: giữ


def test_newer_gateway_inflight_blob_beats_the_local_one(monkeypatch):
    kv = _kv(monkeypatch)
    kv[ac.STATE_KV_KEY] = ac._kv_seal(KEY, {"gateway_inflight": {"at": NOW, "inflight": {"key": "new"}}},
                                         ac.STATE_KV_KEY)
    monkeypatch.setattr(ac.time, "time", lambda: NOW + 60)
    st = {"gateway_inflight": {"at": NOW - 300, "inflight": {"key": "old"}}}
    ac.hydrate_durable_from_kv(st, KEY)
    assert st["gateway_inflight"]["inflight"]["key"] == "new"
    st2 = {"gateway_inflight": {"at": NOW + 5, "inflight": {"key": "local"}}}
    ac.hydrate_durable_from_kv(st2, KEY)
    assert st2["gateway_inflight"]["inflight"]["key"] == "local"


def _gateway_seen(monkeypatch, state):
    import flop_gateway as gw
    seen = {}

    def fake_run(state, **kw):
        seen.update(json.loads(json.dumps(state.get(gw.KEY))))
        state[gw.KEY] = dict(state.get(gw.KEY) or {}, last_run=kw["now"])
        return {"outcome": "pace_wait", "calls": 0}

    monkeypatch.setattr(gw, "run_step", fake_run)
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "Q one|Q two")
    monkeypatch.setattr(ac, "build_market_context", lambda *a, **k: "")
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    ac.gateway_session_step(state, KEY, NOW)
    return seen


def test_gateway_step_takes_the_newer_durable_inflight_and_the_higher_day_count(monkeypatch):
    import flop_gateway as gw
    day = time.strftime("%Y-%m-%d", time.gmtime(NOW))
    prof = gw.profile_of("testnet")
    st = {gw.KEY: {"profile": prof, "last_run": NOW - 600, "inflight": {"key": "old", "ts": NOW - 600},
                   "day_spent": {"day": day, "spent": 5.0}},
          "gateway_inflight": {"at": NOW - 300, "profile": prof, "inflight": None,
                               "day_spent": {"day": day, "spent": 9.0}}}
    seen = _gateway_seen(monkeypatch, st)
    assert seen.get("inflight") is None and seen["day_spent"]["spent"] == 9.0   # lượt N đã đối soát + chi thêm
    st = {gw.KEY: {"profile": prof, "last_run": NOW - 600, "day_spent": {"day": day, "spent": 5.0}},
          "gateway_inflight": {"at": NOW - 300, "profile": prof, "inflight": {"key": "new", "ts": NOW - 300},
                               "day_spent": {"day": day, "spent": 2.0}}}
    seen = _gateway_seen(monkeypatch, st)
    assert seen["inflight"]["key"] == "new" and seen["day_spent"]["spent"] == 5.0   # trần ngày: số lớn hơn


# --- M1: offer quá đắt so với việc thật ------------------------------------------------------------------------------

def test_plan_refuses_an_offer_far_above_the_work():
    kw = dict(prompt="q" * 40, max_tokens=64, gn_per_token=2.0, cap_gfs=10.0, price=Decimal("0.003"),
              escrow_cap=Decimal(100), settle_target=300, margin=0.2)
    plan, why = fd.plan_session(min_escrow=Decimal(50), max_overpay=3.0, overpay_min=Decimal(1), **kw)
    assert plan is None and "quá đắt" in why
    assert fd.plan_session(min_escrow=Decimal(50), **kw)[0]["escrow"] == "50"            # tắt kiểm tra: như cũ
    assert fd.plan_session(min_escrow=Decimal("0.5"), max_overpay=3.0, overpay_min=Decimal(1), **kw)[0]  # dư < 1 FLOP


def test_overpriced_miner_is_skipped_with_one_alert(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")         # trần ngày 25 mặc định sẽ chặn trước (daily_cap)
    st, alerts, cli = {}, [], CLI()
    r = step(st, cli, offers=[offer(min_escrow=50 * 10 ** 18)], alerts=alerts)
    assert r["outcome"] == "no_offer" and "quá đắt" in r["reason"] and cli.sessions() == []
    assert mst(st)["wait_why"] == "offer overpriced" and sum("quá đắt" in a for a in alerts) == 1
    step(st, CLI(), offers=[offer(min_escrow=50 * 10 ** 18)], alerts=alerts, now=NOW + 2 * 3600)
    assert sum("quá đắt" in a for a in alerts) == 1                                   # không báo lặp
    step(st, CLI(), alerts=alerts, now=NOW + 4 * 3600)                                   # miner hạ giá
    assert "overpay_alerted" not in mst(st)


# --- M7: trần chung cả hai đường ---------------------------------------------------------------------------------------

def test_combined_room_stops_direct_purchases(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    cli = CLI()
    r = step({}, cli, spend_room=lambda: 0.07)                      # đủ 1 phiên 0.05, không đủ phiên thứ 2
    assert len(cli.sessions()) == 1 and "FLOP_MAX_SPEND_PER_DAY" in (r.get("reason") or "")
    cli = CLI()
    r = step({}, cli, spend_room=lambda: 0)
    assert r["outcome"] == "daily_cap" and cli.sessions() == []


def test_combined_spend_room_sums_both_paths(monkeypatch):
    import flop_gateway as gw
    day = time.strftime("%Y-%m-%d", time.gmtime(NOW))
    st = {gw.KEY: {"day_spent": {"day": day, "spent": 1000.0}}, fd.KEY: {"day": {"day": day, "escrow": 1400.0}}}
    assert ac.combined_spend_room(st, NOW) == pytest.approx(100.0)              # mặc định 2500
    monkeypatch.setenv("FLOP_MAX_SPEND_PER_DAY", "2000")
    assert ac.combined_spend_room(st, NOW) == 0.0
    assert ac.combined_spend_room(st, NOW + 86400) == 2000.0                     # sang ngày mới: đếm lại
    monkeypatch.setenv("FLOP_MAX_SPEND_PER_DAY", "0")
    assert ac.combined_spend_room(st, NOW) is None
    monkeypatch.setenv("FLOP_MAX_SPEND_PER_DAY", "nan")
    assert ac.combined_spend_room(st, NOW) == pytest.approx(100.0)               # rác -> mặc định, không tắt trần


def test_nan_direct_daily_cap_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "nan")
    assert fd.config()[0]["per_day"] == fd.DEFAULT_MAX_PER_DAY


# --- M5: bản niêm phong KV gắn đích (ns/khoá) + giờ --------------------------------------------------------------------

def test_sealed_record_cannot_be_moved_to_another_key():
    raw = ac._kv_seal(KEY, {"rev": 1, "day": {"day": "d", "escrow": 0.0}}, ac.STATE_KV_KEY)
    assert ac._kv_open(raw, KEY, ac.STATE_KV_KEY)["rev"] == 1
    assert ac._kv_open(raw, KEY, ac.DIRECT_KV_KEY) is None                     # chép sang khoá khác: bỏ
    forged = json.loads(raw)
    forged["k"] = ac._kv_target(ac.DIRECT_KV_KEY)                               # sửa đích: chữ ký hỏng
    assert ac._kv_open(json.dumps(forged), KEY, ac.DIRECT_KV_KEY) is None
    assert ac._kv_seal_time(raw) is not None


def test_legacy_seals_are_accepted_only_until_the_cutoff(monkeypatch):
    raw = ac._kv_seal(KEY, {"x": 1})                                            # bản cũ: chỉ ký thân
    monkeypatch.setattr(ac.time, "time", lambda: ac.KV_LEGACY_SEAL_UNTIL - 60)
    assert ac._kv_open(raw, KEY, ac.STATE_KV_KEY) == {"x": 1}
    monkeypatch.setattr(ac.time, "time", lambda: ac.KV_LEGACY_SEAL_UNTIL + 60)
    assert ac._kv_open(raw, KEY, ac.STATE_KV_KEY) is None


def test_restoring_direct_state_from_an_old_kv_copy_alerts(monkeypatch):
    kv = _kv(monkeypatch)
    sent = []
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or True)
    monkeypatch.setattr(ac.time, "time", lambda: NOW)
    kv[ac.DIRECT_KV_KEY] = ac._kv_seal(KEY, {"rev": 3, "pending": []}, ac.DIRECT_KV_KEY)
    monkeypatch.setattr(ac.time, "time", lambda: NOW + ac.DIRECT_KV_STALE_SEC + 60)
    st = {}
    assert ac.direct_kv_hydrate(st, KEY) and st[fd.KEY]["rev"] == 3 and any("niêm phong" in m for m in sent)


# --- M2: phiên trả escrow mà không có câu trả lời ---------------------------------------------------------------------

def test_three_empty_sessions_in_a_row_hold_the_miner(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "4")
    empty = [(0, json.dumps({"ok": True, "channel": "0x" + f"{i:064x}", "reply": "", "completion_tokens": "0"}), "")
             for i in range(1, 5)]
    st, alerts, cli = {}, [], SeqCLI(empty)
    r = step(st, cli, alerts=alerts)
    assert len(cli.sessions()) == 3 and r["empty_sessions"] == 3                # dừng sau phiên rỗng thứ 3
    assert mst(st)["wait_why"] == "empty answers" and mst(st)["wait_until"] == NOW + fd.EMPTY_HOLD_SEC
    assert any("không trả lời" in a for a in alerts)
    assert all(p.get("empty") for p in st[fd.KEY]["pending"])


def test_a_real_answer_resets_the_empty_streak(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    seq = [(0, json.dumps({"ok": True, "channel": "0x" + f"{i:064x}", "reply": r, "completion_tokens": t}), "")
           for i, (r, t) in enumerate([("", "0"), ("", "0"), ("OK", "12")], 1)]
    st = {}
    step(st, SeqCLI(seq))
    assert "empty_streak" not in mst(st) and not mst(st).get("wait_until")


# --- M4: cô lập CLI nhận khoá ví ------------------------------------------------------------------------------------

def test_unpinned_image_override_is_refused(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_IMAGE", "ghcr.io/flop-labs/flop-core/cli:latest")
    cli = CLI()
    r = step({}, cli)
    assert r["outcome"] == "unconfigured" and "sha256" in r["reason"] and cli.calls == []


def test_pinned_image_override_is_used(monkeypatch):
    img = "ghcr.io/flop-labs/flop-core/cli:v9@sha256:" + "ab" * 32
    monkeypatch.setenv("FLOP_DIRECT_IMAGE", img)
    cli = CLI()
    step({}, cli)
    assert all(img in c["cmd"] for c in cli.calls) and cli.calls


def test_cli_command_never_uses_an_unpinned_image(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_IMAGE", "evil/cli:latest")
    cmd, _ = fd.cli_command("/tmp/w", [])
    assert cmd[-1] == fd.DEFAULT_IMAGE                                          # chốt thứ hai, ngoài config()


def test_container_uses_the_bridge_network_by_default(monkeypatch):
    cmd, _ = fd.cli_command("/tmp/w", [])
    assert cmd[cmd.index("--network") + 1] == "bridge"
    monkeypatch.setenv("FLOP_DIRECT_DOCKER_NETWORK", "host")
    cmd, _ = fd.cli_command("/tmp/w", [])
    assert cmd[cmd.index("--network") + 1] == "host"
    monkeypatch.setenv("FLOP_DIRECT_DOCKER_NETWORK", "macvlan")
    assert any("FLOP_DIRECT_DOCKER_NETWORK" in e for e in fd.config()[1])


def test_cli_process_does_not_inherit_the_agents_secrets(monkeypatch):
    for k in ("AGENT_PRIVATE_KEY", "FLOP_WALLET_SEED_HEX", "GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(k, "secret-" + k)
    monkeypatch.setenv("PATH", "/usr/bin")
    seen = {}

    class P:
        returncode, stdout, stderr = 0, "{}", ""

    monkeypatch.setattr(fd.subprocess, "run", lambda cmd, env=None, **k: seen.update(env) or P())
    fd._run(["node", "cli.js"], {fd.PASSWORD_ENV: "pw"}, 5)
    assert seen.get("PATH") == "/usr/bin" and seen[fd.PASSWORD_ENV] == "pw"
    assert not [k for k, v in seen.items() if str(v).startswith("secret-")]


# --- L1: đề xoay cả khi phiên không rõ kết quả ---------------------------------------------------------------------

def test_prompt_rotates_after_an_unknown_outcome():
    st, cli = {}, CLI(session=(None, "", ""))
    step(st, cli, prompts=["Q-one", "Q-two"])
    for v in st[fd.KEY]["miners"].values():
        v["unknown_until"] = 0
    cli2 = CLI()
    step(st, cli2, prompts=["Q-one", "Q-two"], now=NOW + 300)
    sent = [c["cmd"][c["cmd"].index("--prompt") + 1] for c in cli.sessions() + cli2.sessions()]
    assert sent == ["Q-one", "Q-two"]                                       # trước: gửi lại "Q-one"


# --- L2: finalize kênh settle cưỡng bức cả khi mua trực tiếp đã tắt -------------------------------------------------

def test_force_settled_channel_is_finalized_even_when_direct_buying_is_off(monkeypatch):
    st = {}
    step(st, CLI(session=FORCED))
    monkeypatch.setenv("FLOP_DIRECT_ENABLED", "off")
    cli = FinCLI()
    r = step(st, cli, explorer={CH: STILL_OPEN}, now=NOW + fd.FINALIZE_AFTER_SEC + 1)
    assert r["outcome"] == "off" and len(cli.finalizes()) == 1 and cli.sessions() == []
    assert [p for p in st[fd.KEY]["pending"] if p["channel"] == CH][0]["fin_tx"].startswith("0xaa")


def test_force_settled_channel_is_finalized_even_with_a_config_error(monkeypatch):
    st = {}
    step(st, CLI(session=FORCED))
    monkeypatch.setenv("FLOP_DIRECT_VIA", "nonsense")
    cli = FinCLI()
    r = step(st, cli, explorer={CH: STILL_OPEN}, now=NOW + fd.FINALIZE_AFTER_SEC + 1)
    assert r["outcome"] == "unconfigured" and len(cli.finalizes()) == 1


# --- L3: phản hồi explorer thiếu trường không được ghi sổ ------------------------------------------------------------

@pytest.mark.parametrize("drop", ["agent", "observationHead"])
def test_paid_channel_missing_a_field_is_not_booked(drop):
    info = {k: v for k, v in paid().items() if k != drop}
    assert fd.classify_channel(info, ADDR)[0] == "open"
    assert fd.classify_channel(paid(), ADDR)[0] == "paid"


# --- L4: did:key trong danh sách chặn được đổi sang ví SS58 của nó ---------------------------------------------------

def test_did_entries_in_the_deny_list_block_that_dids_wallet(monkeypatch):
    sibling = Ed25519PrivateKey.from_private_bytes(bytes([42]) * 32)
    sibling_did = ac.did_of(sibling)
    sibling_wallet = fg.wallet_address(sibling)
    assert ac.did_key_ss58(sibling_did) == sibling_wallet
    monkeypatch.setenv("FLOP_DIRECT_MINER", sibling_wallet)
    cli = CLI()
    r = step({}, cli, offers=[offer(miner=sibling_wallet)], deny=ac.direct_deny_list([sibling_did]))
    assert r["outcome"] == "refused" and cli.calls == []
    assert ac.direct_deny_list(["did:key:zNOTVALID", " ", sibling_wallet]) == [sibling_wallet]


# --- L7: rail x402 kiểm số tiền đã khoá -------------------------------------------------------------------------------

def test_value_rail_lock_must_cover_the_deal_amount():
    import flop_rail_x402 as x
    st = {"funded": True, "withdrawn": False, "refunded": False, "hashlock": "0x" + "ab" * 32,
          "timelock_ms": 1788399477208, "payee": "0x" + "11" * 20, "amount": "1000"}
    args = (st, "0x" + "ab" * 32, 1788399477208, "0x" + "11" * 20)
    assert x.verify_lock_state(*args) and x.verify_lock_state(*args, min_amount="1000")
    assert not x.verify_lock_state(*args, min_amount="1001")
    assert not x.verify_lock_state(*args, min_amount="1.5")                      # không đọc được: đóng
    assert not x.verify_lock_state({**st, "amount": None}, *args[1:], min_amount="1")


# --- L8: preimage tclk mã hoá trong state.json -------------------------------------------------------------------------

def test_tclk_preimages_are_sealed_and_legacy_ones_migrated():
    import flop_tclk
    seal, open_ = ac._tclk_vault(KEY)
    stored = flop_tclk._store_preimage("0x" + "cd" * 32, seal)
    assert "preimage" not in stored and "cd" * 8 not in json.dumps(stored)
    assert flop_tclk._load_preimage(stored, open_) == "0x" + "cd" * 32
    assert flop_tclk._load_preimage(stored, ac._tclk_vault(Ed25519PrivateKey.generate())[1]) is None   # khoá khác
    st = {"tclk_secrets": {"c1": {"preimage": "0x" + "ef" * 32, "statement": "0x" + "00" * 32, "rails": ["paper"],
                                  "claimByMs": 10 ** 15, "refundAfterMs": 10 ** 15 + 1, "offer_id": "o",
                                  "payer_did": "did:key:zX"}}}
    flop_tclk.run_tclk_complete(lambda room: {"messages": []}, lambda ns, k: None, lambda room, t: True, None, st,
                                my_did="did:key:zMe", now_ms=10 ** 12, seal_fn=seal, open_fn=open_, log=lambda m: None)
    meta = st["tclk_secrets"]["c1"]
    assert "preimage" not in meta and open_(meta["preimage_enc"]) == "0x" + "ef" * 32


# --- mua trực tiếp TẮT + mất state.json: kênh chờ / phiên dở trên KV vẫn được đối soát ------------------------------

def _direct_off_env(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_ENABLED", "off")
    kv, gets = {}, []
    monkeypatch.setattr(ac, "kv_set", lambda pk, did, k, v: kv.update({k: v}) or True)
    monkeypatch.setattr(ac, "kv_get", lambda k: gets.append(k) or kv.get(k))
    ran = []
    monkeypatch.setattr(fd, "run_step", lambda state, **kw: ran.append(json.loads(json.dumps(state.get(fd.KEY))))
                        or {"outcome": "off", "settled": 0})
    return kv, gets, ran


def test_direct_off_after_cache_loss_reconciles_pending_channels_from_kv(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    kv[ac.DIRECT_KV_KEY] = ac._kv_seal(KEY, {"rev": 4, "pending": [{"channel": CH, "ts": NOW, "network": "testnet"}]},
                                       ac.DIRECT_KV_KEY)
    st = {}                                                                     # state.json vừa mất
    ac.direct_session_step(st, KEY, NOW)
    assert ran and ran[0]["pending"][0]["channel"] == CH


def test_direct_off_with_nothing_on_kv_checks_at_most_every_six_hours(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    st = {}
    assert ac.direct_session_step(st, KEY, NOW) == "off" and gets == [ac.DIRECT_KV_KEY] and not ran
    assert fd.KEY not in st
    ac.direct_session_step(st, KEY, NOW + 300)
    assert gets == [ac.DIRECT_KV_KEY]                                           # chưa tới hạn đọc lại
    ac.direct_session_step(st, KEY, NOW + ac.DIRECT_KV_OFF_CHECK_SEC + 1)
    assert len(gets) == 2


def test_direct_off_still_recovers_an_unfinished_session_mark(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    st = {fd.KEY: {"attempt": {"ts": NOW, "miner": MINER, "escrow": "1", "network": "testnet"}}}
    ac.direct_session_step(st, KEY, NOW)
    assert ran and ran[0]["attempt"]["miner"] == MINER                          # trước: trả "off", mốc bị bỏ quên


def test_direct_off_with_intact_cache_makes_no_kv_read(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    st = {fd.KEY: {"pending": [], "day": {"day": "d", "escrow": 0.0}}}
    assert ac.direct_session_step(st, KEY, NOW) == "off" and gets == [] and not ran



def test_direct_off_does_not_repeat_a_stale_alert_for_finished_kv_state(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    sent = []
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or True)
    monkeypatch.setattr(ac.time, "time", lambda: NOW)
    kv[ac.DIRECT_KV_KEY] = ac._kv_seal(KEY, {"rev": 9, "pending": [], "done": [fd._short(CH)]}, ac.DIRECT_KV_KEY)
    st = {}
    for i in range(4):                                                          # bản KV đã cũ, không còn việc dở
        t = NOW + 7 * 3600 + i * (ac.DIRECT_KV_OFF_CHECK_SEC + 1)
        monkeypatch.setattr(ac.time, "time", lambda t=t: t)
        assert ac.direct_session_step(st, KEY, t) == "off"
    assert len(gets) == 4 and sent == [] and not ran and fd.KEY not in st


def test_direct_off_alerts_once_when_a_stale_kv_copy_has_unfinished_work(monkeypatch):
    kv, gets, ran = _direct_off_env(monkeypatch)
    sent = []
    monkeypatch.setattr(ac, "_telegram_send", lambda m: sent.append(m) or True)
    monkeypatch.setattr(ac.time, "time", lambda: NOW)
    kv[ac.DIRECT_KV_KEY] = ac._kv_seal(KEY, {"rev": 2, "pending": [{"channel": CH, "ts": NOW, "network": "testnet"}]},
                                       ac.DIRECT_KV_KEY)
    t = NOW + 7 * 3600
    monkeypatch.setattr(ac.time, "time", lambda: t)
    st = {}
    ac.direct_session_step(st, KEY, t)
    assert ran and sum("niêm phong" in m for m in sent) == 1


# --- các chốt chặn tiền ở đường escrow CỐ ĐỊNH (FLOP_DIRECT_MAX_FLOP) — trước đây chưa có test chạy qua ----------------

def _two_ok():
    return SeqCLI([(0, json.dumps({"ok": True, "channel": "0x" + f"{i:064x}"}), "") for i in (1, 2, 3)])


def test_fixed_escrow_respects_the_daily_cap(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.05")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "0.08")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    st, cli = {}, _two_ok()
    r = step(st, cli)
    assert len(cli.sessions()) == 1 and st[fd.KEY]["day"]["escrow"] == pytest.approx(0.05)
    assert "trần" in (r.get("reason") or "")


def test_fixed_escrow_respects_the_combined_cap(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.05")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "2000")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    st, cli = {}, _two_ok()
    r = step(st, cli, spend_room=lambda: 0.07)
    assert len(cli.sessions()) == 1 and "FLOP_MAX_SPEND_PER_DAY" in (r.get("reason") or "")


def test_clean_refusal_gives_the_escrow_back_to_this_runs_balance(monkeypatch):
    m2 = fg.ss58_encode(bytes([8]) * 32)
    monkeypatch.delenv("FLOP_DIRECT_MINER")
    monkeypatch.delenv("FLOP_DIRECT_ENDPOINT")
    monkeypatch.setenv("FLOP_DIRECT_MINERS", f"{MINER} https://a.example;{m2} https://b.example")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "2")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0")
    refused = (1, "", json.dumps({"ok": False, "code": "MINER_BUSY", "message": "miner busy"}))
    ok = (0, json.dumps({"ok": True, "channel": CH}), "")
    cli = SeqCLI([refused, ok])
    offers = {MINER: [offer(miner=MINER)], m2: [offer(miner=m2)]}
    r = step({}, cli, balance_fn=lambda a: Decimal("0.06"), offers_fn=lambda mi, mh: offers[mi])
    assert len(cli.sessions()) == 2 and r["opened"] == 1          # không trả lại: còn 0.01 -> low_balance, 1 phiên


# --- kênh MẤT DẤU: ghi KV lỗi + cache cũ -> state lẫn KV quên kênh CLI đã báo id ------------------------------------

def _lost_state():
    """State cũ: biết phiên trước (last_attempt) với MINER, không biết kênh mở sau đó."""
    return {fd.KEY: {"last_attempt": NOW - 3600, "miners": {fd._mkey(MINER): {"sessions": 1}}}}


def _row(cid, miner=MINER, opened=NOW - 1800, status="PAID", agent=ADDR):
    return {"channelId": cid, "agent": agent, "miner": miner, "openedAt": opened * 1000, "paymentStatus": status,
            "escrow": str(5 * 10 ** 16)}


def test_lost_channel_opened_after_the_last_known_session_is_tracked_and_booked():
    st, alerts = _lost_state(), []
    step(st, CLI(), explorer={CH: paid()}, own_channels_fn=lambda a: [_row(CH)], alerts=alerts)
    led = tm.load_ledger()
    assert any(e.get("ref") == CH for e in led.get("entries", []))              # PAID -> ghi sổ đúng một lần
    assert any("mất dấu" in a or "state.json/KV cũ" in a for a in alerts)


def test_lost_channel_sweep_ignores_what_it_cannot_attribute():
    rows = [_row(CH, opened=NOW - 7200),                                        # trước phiên state biết: đã xử lý
            _row(CH2, miner=OTHER),                                             # miner chưa từng mua trực tiếp
            _row("0x" + "ef" * 32, status="REFUNDED"),                          # escrow đã về ví
            _row("0x" + "12" * 32, agent=OTHER)]                                # ví khác
    st = _lost_state()
    step(st, CLI(session=(1, "", json.dumps({"ok": False, "message": "insufficient balance"}))),
         own_channels_fn=lambda a: rows)
    assert [p for p in st[fd.KEY].get("pending") or [] if "mất dấu" in str(p.get("error"))] == []


def test_lost_channel_sweep_needs_a_known_previous_session():
    seen = []
    st = {fd.KEY: {"miners": {fd._mkey(MINER): {"sessions": 1}}}}             # không có last_attempt
    step(st, CLI(session=(1, "", json.dumps({"ok": False, "message": "insufficient balance"}))),
         own_channels_fn=lambda a: seen.append(a) or [_row(CH)])
    assert not any("mất dấu" in str(p.get("error")) for p in st[fd.KEY].get("pending") or [])


def test_done_channel_the_ledger_lost_is_booked_again():
    """Sổ token ghi KV lỗi rồi cache cũ tua sổ về trước lần ghi, còn trạng thái mua trực tiếp (KV khác) vẫn nói kênh đã
    xong -> kênh PAID không bao giờ vào sổ (fuzz seed 128). Sổ chưa có -> đưa lại vào chờ; sổ có rồi -> bỏ qua."""
    st, alerts = _lost_state(), []
    st[fd.KEY]["done"] = [fd._short(CH)]
    step(st, CLI(session=(1, "", json.dumps({"ok": False, "message": "insufficient balance"}))),
         explorer={CH: paid()}, own_channels_fn=lambda a: [_row(CH, opened=NOW - 7200)],
         booked_fn=lambda cid: tm.direct_booked(cid), alerts=alerts)
    assert sum(1 for e in tm.load_ledger().get("entries", []) if e.get("ref") == CH) == 1
    st2 = _lost_state()
    st2[fd.KEY]["done"] = [fd._short(CH)]
    step(st2, CLI(session=(1, "", json.dumps({"ok": False, "message": "insufficient balance"}))),
         explorer={CH: paid()}, own_channels_fn=lambda a: [_row(CH, opened=NOW - 7200)],
         booked_fn=lambda cid: tm.direct_booked(cid))
    assert sum(1 for e in tm.load_ledger().get("entries", []) if e.get("ref") == CH) == 1   # không ghi lần hai


def test_agent_ignores_a_non_live_explorer_balance(monkeypatch):
    # FLOPScan trả "balance":"0","liveBalance":false khi chỉ có số trong cache: KHÔNG được đọc thành ví rỗng (low_balance).
    monkeypatch.setenv("FLOP_GATEWAY_PROMPTS", "Explain optimistic versus pessimistic locking in distributed databases.")
    monkeypatch.setenv("FLOP_DIRECT_VIA", "force")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.005")
    cli = CLI()
    monkeypatch.setattr(fd, "_run", cli)

    class _R:
        status_code = 200
        text = ""

        def __init__(self, data):
            self._d = data

        def json(self):
            return self._d

        def raise_for_status(self):
            return None

    def get(url, **k):
        if "/api/accounts/" in url:
            return _R({"balance": "0", "nonce": 0, "liveBalance": False})
        return _R({})

    monkeypatch.setattr(ac.requests, "get", get)
    monkeypatch.setattr(ac, "kv_set", lambda *a, **k: True)
    monkeypatch.setattr(ac, "_telegram_send", lambda m: True)
    assert ac.direct_session_step({}, KEY, NOW) == "opened"


# --- khoản giữ "không rõ kết quả" gỡ sớm theo nonce ví (testnet 27/11) ---------------------------------------------

_UNKNOWN = (1, "", json.dumps({"ok": False, "code": "SUBMISSION_UNKNOWN",
                               "message": "open submission outcome unknown; retain the original intent and reconcile "
                                          "before retrying"}))


def _force(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_VIA", "force")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", "0.5")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "9")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")


def test_outcome_unknown_stops_the_run_and_holds_only_that_miner(monkeypatch, three_miners):
    _force(monkeypatch)
    first = fd.config()[0]["miners"][0]["miner"]
    cli, st = MultiCLI(by_miner={first: _UNKNOWN}), {}
    r = step(st, cli, nonce_fn=lambda a: 4)
    assert r["outcome"] == "unknown_outcome" and cli.miners() == [first]     # không thử miner kế: lỗi RPC/chain chung
    h = mst(st, first)
    assert h["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC and h["unknown_nonce"] == 4
    assert h["unknown_escrow"] == "0.5" and st[fd.KEY]["day"]["escrow"] == 0.5
    others = [k for k in st[fd.KEY].get("miners", {}) if k != fd._mkey(first)]
    assert all(not st[fd.KEY]["miners"][k].get("unknown_until") for k in others)


def test_unchanged_nonce_releases_the_hold_and_the_day_escrow(monkeypatch, three_miners):
    _force(monkeypatch)
    first = fd.config()[0]["miners"][0]["miner"]
    st = {}
    step(st, MultiCLI(by_miner={first: _UNKNOWN}), nonce_fn=lambda a: 4)
    assert st[fd.KEY]["unknown_escrow"]
    cli = MultiCLI()                                       # chưa đủ NONCE_RELEASE_SEC: vẫn giữ miner đó
    step(st, cli, nonce_fn=lambda a: 4, now=NOW + 300)
    assert first not in cli.miners() and mst(st, first).get("unknown_until")
    logs = []
    cli = MultiCLI()
    before = st[fd.KEY]["day"]["escrow"]
    r = fd.run_step(st, agent_key=KEY, now=NOW + fd.NONCE_RELEASE_SEC + 10, prompt="What is 2+2?", network="testnet",
                    fetch_channel=lambda cid: None, runner=cli, alert=lambda m: None, log=logs.append,
                    nonce_fn=lambda a: 4)
    assert not mst(st, first).get("unknown_until") and "unknown_nonce" not in mst(st, first)
    assert not any(len(h) >= 4 and fd._mkey(h[3]) == fd._mkey(first) for h in st[fd.KEY].get("unknown_escrow") or [])
    assert any("gỡ khoản giữ" in x for x in logs) and r["opened"] >= 1
    assert first in cli.miners()
    # trần ngày: 0.5 của phiên không gửi được đã trả lại, cộng phần của các phiên mới mở
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(before - 0.5 + 0.5 * r["opened"])


@pytest.mark.parametrize("later", [5, None])
def test_advanced_or_unreadable_nonce_keeps_the_hold(monkeypatch, three_miners, later):
    _force(monkeypatch)
    first = fd.config()[0]["miners"][0]["miner"]
    st = {}
    step(st, MultiCLI(by_miner={first: _UNKNOWN}), nonce_fn=lambda a: 4)
    cli = MultiCLI()
    step(st, cli, nonce_fn=lambda a: later, now=NOW + fd.NONCE_RELEASE_SEC + 10)
    assert first not in cli.miners() and mst(st, first)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC
    assert st[fd.KEY]["unknown_escrow"]


def test_no_nonce_reader_keeps_the_old_six_hour_hold(monkeypatch, three_miners):
    _force(monkeypatch)
    first = fd.config()[0]["miners"][0]["miner"]
    st = {}
    step(st, MultiCLI(by_miner={first: _UNKNOWN}))
    assert "unknown_nonce" not in mst(st, first)
    cli = MultiCLI()
    step(st, cli, now=NOW + fd.NONCE_RELEASE_SEC + 10)
    assert first not in cli.miners()


def test_an_interrupted_attempt_is_released_by_nonce_too(monkeypatch):
    _force(monkeypatch)
    st = {fd.KEY: {"attempt": {"ts": NOW, "network": "testnet", "miner": MINER, "escrow": "0.5", "nonce": 7},
                   "day": {"day": __import__("time").strftime("%Y-%m-%d", __import__("time").gmtime(NOW)),
                           "escrow": 0.5}}}
    cli = MultiCLI()
    step(st, cli, nonce_fn=lambda a: 7, now=NOW + 60)       # lượt sau ngay: giữ (chưa đủ thời gian)
    assert MINER not in cli.miners() and mst(st)["unknown_nonce"] == 7
    cli = MultiCLI()
    step(st, cli, nonce_fn=lambda a: 7, now=NOW + fd.NONCE_RELEASE_SEC + 5)
    assert cli.miners() and set(cli.miners()) == {MINER} and not mst(st).get("unknown_until")


def test_hold_nonce_survives_the_kv_backup():
    g = {"miners": {"k": {"unknown_until": 9, "unknown_nonce": 4, "unknown_since": 1, "unknown_escrow": "0.5",
                          "unknown_day": "2026-11-27"}}}
    assert fd.durable_view(g)["miners"]["k"]["unknown_nonce"] == 4


# --- FLOP_DIRECT_FORGET: operator bỏ kênh lỗi "ma" (explorer 404) --------------------------------------------------

def _ghost_state(day_escrow=1.02):
    import time as _t
    ts = NOW - 2700
    ghost = "0x60fbb0a36138ef4e5dfd7e8bd538316981bfdbdea706a9f16f3a51b03d8586c9"
    return ghost, {fd.KEY: {
        "day": {"day": _t.strftime("%Y-%m-%d", _t.gmtime(NOW)), "escrow": day_escrow},
        "miners": {fd._mkey(MINER): {"unknown_until": ts + fd.UNKNOWN_HOLD_SEC, "cap": 50.0}},
        "pending": [{"channel": ghost, "ts": ts, "network": "testnet", "miner": MINER, "max_flop": "0.5",
                     "error": "open submission outcome unknown; retain the original intent "}],
        "unknown_escrow": [[ts, "testnet", "0.5", MINER, ts - 60, ts + 840]], "orphan_since": ts, "orphan_last": ts}}


def test_forget_drops_a_ghost_channel_and_unblocks_its_miner(monkeypatch):
    ghost, st = _ghost_state()
    monkeypatch.setenv("FLOP_DIRECT_FORGET", ghost[:14] + ", 0xzz")
    cli = MultiCLI()
    r = step(st, cli, explorer={})                      # explorer: kênh không có (404 -> None)
    assert not any(p.get("channel") == ghost for p in st[fd.KEY]["pending"])
    assert MINER in cli.miners() and r.get("forgotten")
    assert not st[fd.KEY].get("unknown_escrow")
    assert st[fd.KEY]["day"]["escrow"] == pytest.approx(1.02 - 0.5 + 0.01 * r["opened"], abs=0.05)


def test_forget_keeps_a_channel_the_explorer_knows(monkeypatch):
    ghost, st = _ghost_state()
    monkeypatch.setenv("FLOP_DIRECT_FORGET", ghost)
    info = {"agent": ADDR, "status": "open", "paymentStatus": "LOCKED", "observationHead": "finalized"}
    cli = MultiCLI()
    step(st, cli, explorer={ghost: info})
    assert any(p.get("channel") == ghost for p in st[fd.KEY]["pending"]) and MINER not in cli.miners()


def test_forget_ignores_short_prefixes_and_healthy_channels(monkeypatch):
    ghost, st = _ghost_state()
    monkeypatch.setenv("FLOP_DIRECT_FORGET", "0x60fb")          # < 12 hex: bỏ qua
    cli = MultiCLI()
    step(st, cli, explorer={})
    assert any(p.get("channel") == ghost for p in st[fd.KEY]["pending"]) and MINER not in cli.miners()


# --- force-open hết hạn: explorer 404 nhưng ví đã expireForceOpen -------------------------------

def _expire_tx(cid, method="expireForceOpen", success=True, section="computeChannel"):
    return {"method": method, "section": section, "sender": ADDR, "params": [cid], "success": success}


def test_refunded_channel_ids_only_successful_own_refund_calls():
    txs = [_expire_tx(CH), _expire_tx(CH2, success=False), _expire_tx("0x" + "ee" * 32, method="forceOpen"),
           _expire_tx("0x" + "ff" * 32, method="timeout"), _expire_tx("0x12", method="timeout"),
           _expire_tx("0x" + "11" * 32, section="balances"), "junk", {"method": "timeout", "success": True}]
    assert fd.refunded_channel_ids(txs) == {CH, "0x" + "ff" * 32}
    assert fd.refunded_channel_ids(None) == set()


def _failed_ack(st, logs=None):
    err = json.dumps({"ok": False, "message": "miner acknowledgement timed out", "channel": CH2})
    step(st, CLI(session=(1, "", err)), log=(logs.append if logs is not None else (lambda m: None)))
    st[fd.KEY]["miners"][fd._mkey(MINER)]["wait_until"] = 0        # bỏ nghỉ 1 giờ: chỉ xét chặn do kênh lỗi
    return st


def test_expired_force_open_frees_the_miner_next_run():
    logs = []
    st = _failed_ack({}, logs)
    assert any("thất bại" in m and "acknowledgement" in m and CH2[:12] in m.lower() for m in logs)
    held = st[fd.KEY]["day"]["escrow"]
    assert held > 0
    cli = CLI()
    r = step(st, cli, now=NOW + 900, own_txs_fn=lambda a: [_expire_tx(CH2)])
    assert r["opened"] == 1 and len(cli.sessions()) == 1          # miner được dùng lại ngay, không chờ 48 giờ
    assert not any(p.get("error") for p in st[fd.KEY]["pending"])
    assert st[fd.KEY]["stats"]["refunded"] == 1


def test_errored_channel_without_refund_tx_still_blocks():
    st = _failed_ack({})
    cli = CLI()
    r = step(st, cli, now=NOW + 900, own_txs_fn=lambda a: [_expire_tx(CH2, success=False)])
    assert r["outcome"] == "pending" and cli.sessions() == []


def test_wallet_tx_read_error_keeps_the_block():
    st = _failed_ack({})

    def boom(a):
        raise RuntimeError("explorer down")
    cli = CLI()
    r = step(st, cli, now=NOW + 900, own_txs_fn=boom)
    assert r["outcome"] == "pending" and cli.sessions() == []


# --- sức khoẻ miner (FLOP_DIRECT_HEALTH) -----------------------------------------------------------

def _hch(ago, status="PAID"):
    return {"openedAt": (NOW - ago) * 1000, "paymentStatus": status, "agent": OTHER}


def test_miner_health_labels():
    assert fd.miner_health([], NOW) == ("new", 0, None)
    assert fd.miner_health([_hch(600), _hch(900), _hch(1200, "REFUNDED")], NOW) == ("ok", 2, NOW - 600)
    old = fd.HEALTH_STALE_SEC + 60
    assert fd.miner_health([_hch(300, "LOCKED"), _hch(old)], NOW) == ("stale", 0, NOW - old)
    assert fd.miner_health([_hch(300, "REFUNDED")], NOW)[0] == "stale"
    assert fd.miner_health(["junk", {"openedAt": "x"}], NOW)[0] == "new"


def _health_fn(table):
    return lambda miner: table.get(miner, [])


def test_paying_miner_is_tried_first(monkeypatch, three_miners):
    stale = [_hch(fd.HEALTH_STALE_SEC + 600)]
    table = {MINER: stale, M2: [_hch(200, "REFUNDED"), _hch(900)], M3: [_hch(300), _hch(700), _hch(800)]}
    cli = MultiCLI()
    r = step({}, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table))
    assert r["opened"] == 1 and cli.miners() == [M3]


def test_most_recently_paying_miner_beats_a_busier_one_that_just_stopped(monkeypatch, three_miners):
    # M2: nhiều PAID nhưng PAID cuối đã 2 giờ trước (vừa hỏng); M3: ít PAID nhưng vừa trả 5 phút trước.
    busy_dead = [_hch(fd.HEALTH_LOCKED_SEC + 600, "LOCKED")] + [_hch(7200 + 60 * i) for i in range(20)]
    table = {MINER: [_hch(fd.HEALTH_STALE_SEC + 600)], M2: busy_dead, M3: [_hch(300), _hch(900)]}
    cli = MultiCLI()
    step({}, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table))
    assert cli.miners() == [M3]


def test_stale_miner_is_probed_at_most_every_probe_window(monkeypatch):
    table = {MINER: [_hch(fd.HEALTH_STALE_SEC + 600)]}
    logs, st = [], {}
    cli = CLI()
    step(st, cli, miner_channels_fn=_health_fn(table), log=logs.append)
    assert len(cli.sessions()) == 1 and any("thăm dò" in m for m in logs)       # thăm dò một lần
    cli2 = CLI()
    r = step(st, cli2, now=NOW + 1800, miner_channels_fn=_health_fn(table))
    assert r["outcome"] == "stale" and cli2.sessions() == []
    cli3 = CLI()
    step(st, cli3, now=NOW + fd.STALE_PROBE_SEC + 60, miner_channels_fn=_health_fn(table))
    assert len(cli3.sessions()) == 1


def test_new_miner_without_history_is_not_skipped():
    cli = CLI()
    assert step({}, cli, miner_channels_fn=lambda m: [])["opened"] == 1


def test_health_read_error_or_off_keeps_old_behaviour(monkeypatch):
    def boom(m):
        raise RuntimeError("explorer down")
    cli = CLI()
    assert step({}, cli, miner_channels_fn=boom)["opened"] == 1
    monkeypatch.setenv("FLOP_DIRECT_HEALTH", "off")
    cli2 = CLI()
    assert step({}, cli2, miner_channels_fn=_health_fn({MINER: [_hch(fd.HEALTH_STALE_SEC + 600)]}))["opened"] == 1


def test_repeated_failures_back_off_exponentially():
    err = (1, "", json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "no answer"}))
    st, t = {}, NOW
    waits = []
    for _ in range(5):
        step(st, CLI(session=err), now=t)
        w = mst(st)["wait_until"] - t
        waits.append(w)
        t += w + 1
    assert waits == [3600, 7200, 14400, 28800, 28800]
    step(st, CLI(), now=t)                                                    # thành công -> hết chuỗi lỗi
    assert "fail_streak" not in mst(st)


def test_stale_probe_is_not_spent_when_the_run_stops_before_the_session():
    table = {MINER: [_hch(fd.HEALTH_STALE_SEC + 600)]}
    st, cli = {}, CLI()
    r = step(st, cli, miner_channels_fn=_health_fn(table), rpc_ready_fn=lambda: "RPC lệch 3000s")
    assert r["outcome"] == "rpc_down" and cli.sessions() == []
    assert "probe_at" not in mst(st)                                           # chưa thăm dò thật
    cli2 = CLI()
    step(st, cli2, now=NOW + fd.RPC_BACKOFF_SEC + 60, miner_channels_fn=_health_fn(table))
    assert len(cli2.sessions()) == 1 and mst(st)["probe_at"] == NOW + fd.RPC_BACKOFF_SEC + 60


# --- lấy lại escrow kênh kẹt (flop_recover.mjs) ------------------------------------------------------------------

class RecoverCLI(CLI):
    """CLI giả + script lấy lại escrow: lệnh có `--entrypoint node` trả các dòng JSON trong `recover`."""

    def __init__(self, recover=None, **kw):
        super().__init__(**kw)
        self.recover = recover or {}
        self.recover_calls = []

    def __call__(self, cmd, env, timeout):
        if "--entrypoint" in cmd:
            self.recover_calls.append({"cmd": list(cmd), "env": dict(env)})
            ids = env.get("FLOP_RECOVER_CHANNELS", "").split(",")
            lines = [json.dumps({"channel": c, **self.recover[c]}) for c in ids if c in self.recover]
            return 0, "\n".join(lines + [json.dumps({"done": True})]), ""
        return super().__call__(cmd, env, timeout)


def _locked(agent=ADDR):
    return {"agent": agent, "status": "open", "paymentStatus": "LOCKED", "observationHead": "finalized"}


def _settle_unknown(st):
    err = json.dumps({"ok": False, "message": "cooperative settlement outcome unknown; inspect finalized history",
                      "channel": CH2})
    step(st, CLI(session=(1, "", err)))
    assert mst(st)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC and st[fd.KEY]["pending"][0]["error"]
    return st


def test_recover_command_runs_node_in_the_pinned_image_without_secrets_on_argv():
    cli = RecoverCLI(recover={CH: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0]["channel"] = CH
    st[fd.KEY]["pending"][0]["ts"] = NOW
    step(st, cli, explorer={CH: _locked()}, now=NOW + fd.RECOVER_AFTER_SEC + 60)
    c = cli.recover_calls[0]
    assert c["cmd"][:2] == ["docker", "run"] and "-w" in c["cmd"] and c["cmd"][c["cmd"].index("-w") + 1] == "/app"
    assert c["cmd"][c["cmd"].index("--entrypoint") + 1] == "node" and fd.DEFAULT_IMAGE in c["cmd"]
    secret = c["env"]["FLOP_RECOVER_SECRET"]
    assert secret.startswith("0x") and len(secret) == 66 and not any(secret in a for a in c["cmd"])
    assert c["env"]["FLOP_RECOVER_RPC"] == "wss://testnet.flop.network" and c["env"]["FLOP_RECOVER_ADDR"] == ADDR
    assert c["env"]["FLOP_RECOVER_CHANNELS"] == CH and "--input-type=module" in c["cmd"]
    assert st[fd.KEY]["pending"][0]["rec_tx"] == "0xt1"


def test_stuck_channel_is_timed_out_then_refund_frees_the_miner():
    st = _settle_unknown({})
    early = RecoverCLI()
    step(st, early, explorer={CH2: _locked()}, now=NOW + 300)
    assert early.recover_calls == []                                            # chưa tới RECOVER_AFTER_SEC
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    r = step(st, cli, explorer={CH2: _locked()}, now=t1)
    assert len(cli.recover_calls) == 1 and r["outcome"] == "hold_unknown"
    again = RecoverCLI()
    step(st, again, explorer={CH2: _locked()}, now=t1 + fd.RECOVER_RETRY_SEC + 60)
    assert again.recover_calls == []                                            # đã gửi tx: không gửi lại
    refunded = {**_locked(), "status": "timedout", "paymentStatus": "REFUNDED"}
    cli2 = CLI()
    step(st, cli2, explorer={CH2: refunded}, now=t1 + 600)
    assert "unknown_until" not in mst(st) and len(cli2.sessions()) == 1         # hết giữ 6 giờ: miner dùng lại ngay
    assert st[fd.KEY]["stats"]["refunded"] == 1


def test_not_yet_due_on_chain_is_retried_later_without_counting_a_try():
    st = _settle_unknown({})
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "wait", "deadline": "999"}})
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    step(st, cli, explorer={CH2: _locked()}, now=t1)
    p = st[fd.KEY]["pending"][0]
    assert len(cli.recover_calls) == 1 and p["rec_at"] == t1 and not p.get("rec_tries")
    cli2 = RecoverCLI(recover={CH2: {"state": "open", "action": "wait"}})
    step(st, cli2, explorer={CH2: _locked()}, now=t1 + 300)
    assert cli2.recover_calls == []                                             # cách nhau RECOVER_RETRY_SEC


def test_recover_failures_alert_after_max_tries():
    st = _settle_unknown({})
    t, alerts = NOW + fd.RECOVER_AFTER_SEC + 60, []
    for _ in range(fd.RECOVER_MAX_TRIES + 1):
        cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": False, "error": "boom"}})
        step(st, cli, explorer={CH2: _locked()}, now=t, alerts=alerts)
        t += fd.RECOVER_RETRY_SEC + 60
    assert st[fd.KEY]["pending"][0]["rec_tries"] == fd.RECOVER_MAX_TRIES
    assert sum("lấy lại escrow" in a for a in alerts) == 1


def test_recover_waits_for_a_fresh_rpc_and_skips_local_cli(monkeypatch):
    st = _settle_unknown({})
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt"}})
    step(st, cli, explorer={CH2: _locked()}, now=NOW + fd.RECOVER_AFTER_SEC + 60, rpc_ready_fn=lambda: "lệch 40s")
    assert cli.recover_calls == []
    monkeypatch.setenv("FLOP_DIRECT_CLI", "node /x/cli.js")
    logs = []
    assert fd.recover_channels([CH2], wkey=None, addr=ADDR, network="testnet", runner=cli, log=logs.append) == {}
    assert cli.recover_calls == [] and logs


def test_recover_script_is_shipped_and_only_calls_refund_extrinsics():
    src = open(fd.RECOVER_SCRIPT, encoding="utf-8").read()
    assert "client.timeout(id)" in src and "client.expireForceOpen(id)" in src
    assert "secret is not the agent wallet" in src and '"foreign"' in src
    for bad in ("forceSettle", "openChannel", "transfer", "settle(", "finalize("):
        assert bad not in src


def test_legacy_errored_channel_without_hold_mark_still_releases_its_session_hold():
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0].pop("hold")                                        # bản ghi trước bản sửa
    refunded = {**_locked(), "status": "timedout", "paymentStatus": "REFUNDED"}
    cli = CLI()
    step(st, cli, explorer={CH2: refunded}, now=NOW + 900)
    assert "unknown_until" not in mst(st) and len(cli.sessions()) == 1


# --- che seed trong log GitHub Actions ------------------------------------------------------------------------

def test_seed_variants_cover_every_case_and_prefix():
    h = "ab" * 31 + "Cd"
    v = fd.seed_variants(h)
    for x in (h, h.lower(), h.upper(), "0x" + h.lower(), "0x" + h.upper(), "0X" + h.lower()):
        assert x in v
    assert set(fd.seed_variants("0X" + h.upper())) >= {h.lower(), h.upper(), "0x" + h.lower()}  # mọi cách viết
    assert fd.seed_variants("") == [] and fd.seed_variants("not-hex-secret") == ["not-hex-secret"]


def test_actions_mask_prints_only_inside_github_actions(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fd.actions_mask("supersecretvalue")
    assert capsys.readouterr().out == ""                                          # cục bộ: in ra là lộ
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    fd.actions_mask("supersecretvalue", "", "short", "two" + chr(10) + "lines-secret")
    assert capsys.readouterr().out.splitlines() == ["::add-mask::supersecretvalue"]


def test_main_masks_seed_variants_before_anything_else(monkeypatch, capsys):
    import agent_cron as ac
    seed = "0F" * 32
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("AGENT_PRIVATE_KEY", seed)
    monkeypatch.setenv("FLOP_WALLET_SEED_HEX", "")
    ac.mask_seed_secrets()
    masked = {l.split("::add-mask::", 1)[1] for l in capsys.readouterr().out.splitlines()}
    assert {"0x" + seed.lower(), seed.lower(), seed, "0x" + seed} <= masked
    src = open(ac.__file__, encoding="utf-8").read()
    body = src[src.index("def main():"):]
    assert body.index("mask_seed_secrets()") < body.index("print(")


def test_keystore_password_is_masked(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cli = CLI()
    step({}, cli)
    pw = cli.calls[0]["env"][fd.PASSWORD_ENV]
    assert f"::add-mask::{pw}" in capsys.readouterr().out


def test_miner_with_recent_failures_counts_as_degraded():
    # Còn PAID trong 3 giờ nhưng 3 kênh có kết cục gần nhất đều hỏng (hoàn tiền / khoá quá lâu) -> chỉ thăm dò.
    rows = [_hch(fd.HEALTH_LOCKED_SEC + 60, "LOCKED"), _hch(2000, "REFUNDED"), _hch(2400, "REFUNDED"),
            _hch(3000), _hch(3600)]
    assert fd.miner_health(rows, NOW)[0] == "stale"
    # Kênh còn khoá nhưng mới mở (chưa quá HEALTH_LOCKED_SEC) chưa tính là hỏng.
    fresh = [_hch(300, "LOCKED"), _hch(2000, "REFUNDED"), _hch(2400, "REFUNDED"), _hch(3000)]
    assert fd.miner_health(fresh, NOW)[0] == "ok"
    # Có một kênh PAID mới nhất -> hồi lại ngay.
    back = [_hch(100)] + rows
    assert fd.miner_health(back, NOW)[0] == "ok"


def test_fresh_paying_miners_take_turns_and_beat_older_ones(monkeypatch, three_miners):
    # M2 và M3: kết cục gần nhất là PAID -> lần lượt; MINER còn "ok" nhưng kênh gần nhất bị hoàn tiền -> xếp sau.
    table = {MINER: [_hch(600, "REFUNDED"), _hch(4000)], M2: [_hch(120)], M3: [_hch(300)]}
    st, used = {}, []
    for k in range(4):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table), now=NOW + 600 * k)
        used += cli.miners()
    assert set(used[:2]) == {M2, M3} and used[2:] == used[:2] and MINER not in used
    assert mst(st, M2)["last_used"] and mst(st, M3)["last_used"]


def test_paced_run_stops_before_reading_miner_health(monkeypatch, three_miners):
    # Đã cam kết đủ phần được phép tới giờ này -> dừng "paced"/"daily_cap" mà KHÔNG đọc explorer cho từng miner.
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "1")
    seen = []
    day = __import__("time").strftime("%Y-%m-%d", __import__("time").gmtime(NOW))
    st = {fd.KEY: {"day": {"day": day, "escrow": 1.0}}}
    cli = MultiCLI()
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=lambda m: seen.append(m) or [])
    assert r["outcome"] in ("paced", "daily_cap") and seen == [] and cli.sessions() == []


def test_quiet_but_healthy_miners_join_the_rotation(monkeypatch, three_miners):
    # Cả ba: PAID cuối 2 giờ trước, không lỗi nào sau đó (ít khách, không hỏng) -> đều được luân phiên.
    table = {MINER: [_hch(7000)], M2: [_hch(7100)], M3: [_hch(7200)]}
    st, used = {}, []
    for k in range(3):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table), now=NOW + 600 * k)
        used += cli.miners()
    assert sorted(used) == sorted([MINER, M2, M3])


def test_own_failure_streak_takes_a_miner_out_of_the_rotation(monkeypatch, three_miners):
    table = {MINER: [_hch(7000)], M2: [_hch(100)], M3: [_hch(200)]}
    st = {fd.KEY: {"miners": {fd._mkey(M2): {"fail_streak": 1}}}}
    cli = MultiCLI()
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table))
    assert cli.miners() and cli.miners()[0] != M2


def _hce(ago, status="PAID", escrow=2.0):
    return dict(_hch(ago, status), escrow=str(int(escrow * 10 ** 18)))


def test_miner_paid_rate_counts_outcomes_in_window_and_escrow_band():
    rows = [_hce(600), _hce(900), _hce(1200, "REFUNDED"), _hce(fd.HEALTH_LOCKED_SEC + 60, "LOCKED"),
            _hce(300, "LOCKED"),                                   # còn mới: chưa có kết cục
            _hce(fd.HEALTH_RATE_SEC + 60)]                         # ngoài cửa sổ
    assert fd.miner_paid_rate(rows, NOW) == (2, 4)
    assert fd.miner_paid_rate(rows, NOW, 2.0) == (2, 4)
    # Miner đặt escrow tối thiểu: trả đều kênh 3.5 nhưng hỏng mọi kênh <= 2.0 của ví.
    big = [_hce(600 + 60 * i, escrow=3.5) for i in range(10)]
    small = [_hce(4000 + 60 * i, "REFUNDED", escrow=2.0) for i in range(4)]
    assert fd.miner_paid_rate(big + small, NOW) == (10, 14)
    assert fd.miner_paid_rate(big + small, NOW, 2.0) == (0, 4)
    # Quá ít kết cục cỡ của ví -> đếm mọi kênh.
    assert fd.miner_paid_rate(big + small[:2], NOW, 2.0) == (10, 12)
    assert fd.miner_paid_rate([], NOW, 2.0) == (0, 0)
    # Kênh "bụi" (< 0.25 x trần) không tính vào tỉ lệ cỡ của ví.
    dust = [_hce(700 + 60 * i, "REFUNDED", escrow=0.02) for i in range(8)]
    ok4 = [_hce(5000 + 60 * i, escrow=1.0) for i in range(4)]
    assert fd.miner_paid_rate(dust + ok4, NOW, 2.0) == (4, 4)


def test_rate_tier():
    assert fd.rate_tier((0, 0)) == 5 and fd.rate_tier(None) == 5 and fd.rate_tier((5, 3)) == 5
    assert fd.rate_tier((1, 1)) == 6                                # 1/1 không nhảy lên đầu
    assert fd.rate_tier((20, 20)) == 9 and fd.rate_tier((9, 20)) == 4 and fd.rate_tier((0, 10)) == 0


def test_healthy_miner_with_higher_paid_rate_goes_first(monkeypatch, three_miners):
    # Cả ba "ok", kết cục gần nhất PAID; M3 trả 9/10, M2 4/10, MINER 5/10 -> M3 trước dù xoay vòng bắt đầu từ MINER.
    def mk(paid, fail):
        return [_hce(100 + 60 * i) for i in range(paid)] + [_hce(2000 + 60 * i, "REFUNDED") for i in range(fail)]
    table = {MINER: mk(5, 5), M2: mk(4, 6), M3: mk(9, 1)}
    st, used = {}, []
    for k in range(3):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table), now=NOW + 600 * k)
        used += cli.miners()
    assert used[0] == M3 and used.count(M3) == 3                     # bậc cao nhất luôn được chọn
    assert mst(st, M3)["rate"][:2] == [9, 10]
    # Miner tốt nhất lỗi với ví -> rời nhóm khoẻ, miner kế tiếp theo tỉ lệ được dùng.
    st[fd.KEY]["miners"][fd._mkey(M3)]["fail_streak"] = 1
    cli = MultiCLI()
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table), now=NOW + 3000)
    assert cli.miners()[0] == MINER


def test_saved_paid_rate_orders_miners_while_explorer_is_down(monkeypatch, three_miners):
    # Explorer sập, không có sức khoẻ đã lưu, cả ba vừa xong với ví -> tỉ lệ PAID đã lưu (còn hạn) quyết định thứ tự.
    ok_t = NOW - 600
    st = {fd.KEY: {"miners": {fd._mkey(MINER): {"own_ok": ok_t, "rate": [2, 10, NOW - 600]},
                              fd._mkey(M2): {"own_ok": ok_t, "rate": [9, 10, NOW - 600]},
                              fd._mkey(M3): {"own_ok": ok_t, "rate": [9, 10, NOW - fd.HEALTH_CACHE_SEC - 60]}}}}

    def boom(m):
        raise RuntimeError("Era-T reader unavailable")
    cli = MultiCLI()
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=boom)
    assert cli.miners()[0] == M2                                     # M3: tỉ lệ đã hết hạn -> trung tính


def test_durable_view_keeps_rate_only_at_level_zero():
    g = {"miners": {"k": {"rate": [1, 2, NOW], "health": ["ok", 1, NOW, True, NOW], "cap": 1}}}
    assert fd.durable_view(g)["miners"]["k"]["rate"] == [1, 2, NOW]
    assert "rate" not in fd.durable_view(g, 1)["miners"]["k"]


def test_latest_outcome_paid():
    assert fd.latest_outcome_paid([], NOW) is None
    assert fd.latest_outcome_paid([_hch(300, "LOCKED")], NOW) is None                 # còn mới, chưa có kết cục
    assert fd.latest_outcome_paid([_hch(300, "REFUNDED"), _hch(900)], NOW) is False
    assert fd.latest_outcome_paid([_hch(300), _hch(900, "REFUNDED")], NOW) is True
    assert fd.latest_outcome_paid([_hch(fd.HEALTH_LOCKED_SEC + 60, "LOCKED"), _hch(4000)], NOW) is False


# --- explorer sập: dùng sức khoẻ đã lưu (HEALTH_CACHE_SEC) -----------------------------------------------------

def test_explorer_outage_reuses_saved_health_and_skips_further_reads(monkeypatch, three_miners):
    dead = [_hch(fd.HEALTH_STALE_SEC + 600)]
    table = {MINER: dead, M2: [_hch(300)], M3: [_hch(400)]}
    st = {}
    step(st, MultiCLI(), offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table))
    assert mst(st)["health"][0] == "stale" and mst(st)["health"][-1] == NOW     # lưu kèm giờ đọc
    calls, logs = [], []

    def boom(m):
        calls.append(m)
        raise RuntimeError("Era-T reader unavailable")
    for k in range(2):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=boom, log=logs.append,
             now=NOW + 900 * (k + 1))
        assert cli.miners() and MINER not in cli.miners()            # miner chết vẫn bị xếp cuối khi explorer sập
    assert len(calls) == 2                                            # mỗi lượt chỉ một lần gọi hỏng
    assert any("dùng sức khoẻ đã lưu: ok" in m for m in logs)


def test_saved_health_expires_after_the_cache_window(monkeypatch, three_miners):
    table = {MINER: [_hch(fd.HEALTH_STALE_SEC + 600)], M2: [_hch(300)], M3: [_hch(400)]}
    st = {}
    step(st, MultiCLI(), offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table))
    late = NOW + fd.HEALTH_CACHE_SEC + 60
    assert fd.cached_health(mst(st)["health"], late) == ("unknown", 0, None, None)

    def boom(m):
        raise RuntimeError("down")
    cli = MultiCLI()
    assert step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=boom, now=late)["opened"] == 1


def test_cached_health_downgrades_and_rejects_junk():
    assert fd.cached_health(["ok", 3, NOW - 600, True, NOW - 60], NOW) == ("ok", 3, NOW - 600, True)
    old_paid = NOW - fd.HEALTH_STALE_SEC - 60
    assert fd.cached_health(["ok", 1, old_paid, True, NOW - 60], NOW)[0] == "stale"
    for junk in (None, [], "ok", ["ok", 1], ["weird", 0, None, None, NOW], ["ok", "x", None, None, NOW],
                 ["ok", 1, NOW, True, NOW + 999]):
        assert fd.cached_health(junk, NOW) == ("unknown", 0, None, None)


def test_saved_health_is_durable_but_dropped_first_when_kv_is_tight():
    g = {"miners": {"m1": {"health": ["ok", 1, NOW, True, NOW], "fail_streak": 1}, "m2": {"health": ["new", 0, None, None, NOW]}}}
    assert fd.durable_view(g)["miners"]["m1"]["health"][0] == "ok"
    tight = fd.durable_view(g, level=1)["miners"]
    assert tight == {"m1": {"fail_streak": 1}}


# --- explorer sập, không có sức khoẻ đã lưu: xếp theo lịch sử phiên của chính ví -------------------------------

def _down(m):
    raise RuntimeError("Era-T reader unavailable")


def test_own_history_rank():
    assert fd.own_history_rank({}, NOW) == 1
    assert fd.own_history_rank({"own_ok": NOW - 600}, NOW) == 0
    assert fd.own_history_rank({"own_ok": NOW - 600, "own_fail": NOW - 60}, NOW) == 2
    assert fd.own_history_rank({"own_ok": NOW - 60, "own_fail": NOW - 600}, NOW) == 0
    assert fd.own_history_rank({"own_ok": NOW - 60, "fail_streak": 1}, NOW) == 2
    old = NOW - fd.OWN_HISTORY_SEC - 60
    assert fd.own_history_rank({"own_ok": old}, NOW) == 1 and fd.own_history_rank({"own_fail": old}, NOW) == 1


def test_explorer_down_without_saved_health_prefers_miners_that_just_worked_for_us(monkeypatch, three_miners):
    # Vòng xoay bắt đầu ở MINER (vừa lỗi với ví) -> trước đây bị thử trước; nay M3 (vừa xong) lên đầu, M2 (chưa rõ) kế.
    st = {fd.KEY: {"miner_idx": 0, "miners": {fd._mkey(MINER): {"own_fail": NOW - 1800},
                                              fd._mkey(M3): {"own_ok": NOW - 3600}}}}
    cli = MultiCLI()
    step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_down)
    assert cli.miners() == [M3]
    assert mst(st, M3)["own_ok"] == NOW and "own_fail" not in mst(st, M3)


def test_own_failure_and_unknown_outcome_are_recorded():
    err = (1, "", json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "no answer"}))
    st = {}
    step(st, CLI(session=err))
    assert mst(st)["own_fail"] == NOW and fd.own_history_rank(mst(st), NOW) == 2
    st2 = {}
    step(st2, CLI(session=(137, "", "")))                 # container bị giết, không JSON: không rõ kết quả
    assert mst(st2)["own_fail"] == NOW and mst(st2)["unknown_until"] > NOW


# --- explorer sập: đọc thẳng chain (flop_chainscan.mjs) ---------------------------------------------------------

class _ExplorerDown:
    def get(self, cid):
        raise RuntimeError("503 Era-T reader unavailable")


def _boom(addr):
    raise RuntimeError("503")


def _expired(cid, back=5 * 10 ** 17):
    return {cid: {"state": "pendingAck", "action": "expire", "ok": True, "tx": "0xe1", "refunded": str(back)}}


def test_explorer_down_orphan_is_found_on_chain_then_expired_and_frees_the_daily_cap():
    st = {}
    step(st, CLI(session=(None, "", "")))                                      # CLI bị ngắt: không biết id kênh
    day0 = st[fd.KEY]["day"]["escrow"]
    seen = []
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW + 5) * 1000},
            {"channelId": CH2, "agent": OTHER, "miner": MINER, "escrow": "1", "openedAt": (NOW + 5) * 1000}]

    def chain(addr, wins):
        seen.append((addr, wins))
        return rows
    step(st, RecoverCLI(), explorer=_ExplorerDown(), now=NOW + 300, own_channels_fn=_boom, chain_channels_fn=chain)
    pend = st[fd.KEY]["pending"]
    assert seen and seen[0][0] == ADDR and any(a <= NOW + 5 <= b for a, b in seen[0][1])   # khung của phiên bị ngắt
    assert [p["channel"] for p in pend] == [CH] and "chain" in pend[0]["error"] and pend[0]["max_flop"] == "0.05"
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    cli = RecoverCLI(recover=_expired(CH, 5 * 10 ** 16))
    step(st, cli, explorer=_ExplorerDown(), now=t1, own_channels_fn=_boom, chain_channels_fn=chain)
    reopened = len(cli.sessions())                                            # miner được gỡ giữ -> mở phiên mới ngay
    assert len(seen) == 1                                                     # đọc chain có nhịp riêng (CHAIN_SCAN_SEC)
    assert len(cli.recover_calls) == 1 and cli.recover_calls[0]["env"]["FLOP_RECOVER_CHANNELS"] == CH
    assert [p for p in st[fd.KEY]["pending"] if p.get("error")] == [] and fd._short(CH) in st[fd.KEY]["done"]
    assert st[fd.KEY]["stats"]["refunded"] == 1
    assert day0 > 0 and st[fd.KEY]["day"]["escrow"] == pytest.approx(day0 - 0.05 + 0.05 * reopened)  # cọc về -> trả trần


def test_explorer_down_known_failed_channel_is_still_recovered_only_with_the_chain_fallback():
    st = _settle_unknown({})
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    old = RecoverCLI(recover=_expired(CH2))
    step(st, old, explorer=_ExplorerDown(), now=t1)
    assert old.recover_calls == [] and st[fd.KEY]["pending"]                  # không có fallback: như cũ, chờ explorer
    cli = RecoverCLI(recover=_expired(CH2))
    step(st, cli, explorer=_ExplorerDown(), now=t1, chain_channels_fn=lambda a, s: [])
    assert len(cli.recover_calls) == 1 and CH2 not in [p["channel"] for p in st[fd.KEY]["pending"]]
    assert fd._short(CH2) in st[fd.KEY]["done"] and st[fd.KEY]["stats"]["refunded"] == 1                                     # gỡ khoản giữ 6 giờ của đúng phiên đó


def test_explorer_down_closed_on_chain_is_left_to_the_explorer_and_not_reread():
    st = _settle_unknown({})
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    cli = RecoverCLI(recover={CH2: {"state": "closed", "action": "closed"}})
    step(st, cli, explorer=_ExplorerDown(), now=t1, chain_channels_fn=lambda a, s: [])
    p = st[fd.KEY]["pending"][0]
    assert len(cli.recover_calls) == 1 and p["chain_final"] == t1 and "refunded" not in (st[fd.KEY].get("stats") or {})
    again = RecoverCLI(recover={CH2: {"state": "closed", "action": "closed"}})
    step(st, again, explorer=_ExplorerDown(), now=t1 + fd.RECOVER_RETRY_SEC + 60, chain_channels_fn=lambda a, s: [])
    assert again.recover_calls == []


def test_timeout_refund_still_waits_for_the_explorer():
    st = _settle_unknown({})
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt", "refunded": "7"}})
    step(st, cli, explorer=_ExplorerDown(), now=NOW + fd.RECOVER_AFTER_SEC + 60, chain_channels_fn=lambda a, s: [])
    assert st[fd.KEY]["pending"][0]["rec_tx"] == "0xt"                         # kênh Open: miner có thể đã làm một phần


def test_chain_own_channels_runs_the_scan_without_a_seed_and_needs_the_done_line(monkeypatch):
    monkeypatch.delenv("FLOP_DIRECT_CLI", raising=False)
    seen = {}

    def runner(cmd, env, timeout):
        seen.update(cmd=cmd, env=env)
        lines = [{"channelId": CH, "agent": ADDR, "miner": MINER, "escrow": "5", "openedAt": 1000, "block": 9},
                 {"channelId": CH2, "agent": OTHER, "miner": MINER, "escrow": "5", "openedAt": 1000},
                 {"channelId": "nope", "agent": ADDR}, {"done": True, "scanned": 3}]
        return 0, "\n".join(json.dumps(x) for x in lines), ""
    rows = fd.chain_own_channels(ADDR, [(1_000, 1_900)], network="testnet", runner=runner)
    assert rows == [{"channelId": CH, "agent": ADDR, "miner": MINER, "escrow": "5", "openedAt": 1000}]
    assert seen["cmd"][:2] == ["docker", "run"] and fd.DEFAULT_IMAGE in seen["cmd"]
    assert json.loads(seen["env"]["FLOP_SCAN_WINDOWS"]) == [[1000, 1900]] and seen["env"]["FLOP_SCAN_ADDR"] == ADDR
    assert fd.chain_own_channels(ADDR, [], network="testnet", runner=runner) == []
    assert not any(k.startswith("FLOP_RECOVER") for k in seen["env"])         # chỉ đọc: không seed
    with pytest.raises(RuntimeError):
        fd.chain_own_channels(ADDR, [(1_000, 1_900)], network="testnet",
                              runner=lambda c, e, t: (1, json.dumps({"ok": False, "error": "rpc"}), ""))


def test_explorer_down_every_own_chain_channel_goes_to_recovery_even_without_a_matching_hold():
    # Lượt 30/11 06:28Z: chain liệt kê 14 kênh của ví nhưng 7 kênh PendingAck quá hạn không khớp khoản giữ -> không ai
    # gửi expireForceOpen. Giờ mọi kênh ví chain liệt kê (chưa xong) đều đi lấy lại escrow; script tự kiểm hạn trên chain.
    st = {}
    step(st, CLI(session=(None, "", "")))                                      # có khoản giữ -> có quét chain
    third = "0x" + "ef" * 32
    rows = [{"channelId": CH2, "agent": ADDR, "miner": OTHER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW - 7200) * 1000},
            {"channelId": third, "agent": ADDR, "miner": OTHER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW - 7000) * 1000}]
    cli = RecoverCLI(recover={**_expired(CH2, 5 * 10 ** 16), third: {"state": "closed", "action": "closed"}})
    step(st, cli, explorer=_ExplorerDown(), now=NOW + 300, own_channels_fn=_boom, chain_channels_fn=lambda a, w: rows)
    assert set(cli.recover_calls[0]["env"]["FLOP_RECOVER_CHANNELS"].split(",")) == {CH2, third}
    g = st[fd.KEY]
    assert fd._short(CH2) in g["done"] and g["stats"]["refunded"] == 1          # đã hoàn: xong
    assert fd._short(third) in g["chain_closed"] and fd._short(third) not in g["done"]   # đã đóng: để explorer phân xử
    again = RecoverCLI()
    step(st, again, explorer=_ExplorerDown(), now=NOW + 300 + fd.CHAIN_SCAN_SEC, own_channels_fn=_boom,
         chain_channels_fn=lambda a, w: rows)
    assert again.recover_calls == []                                          # không gửi lại kênh đã xong / đã đóng


def test_explorer_down_tracked_channel_out_of_tries_is_retried_when_the_chain_lists_it():
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0].update(rec_tries=fd.RECOVER_MAX_TRIES, rec_at=NOW)
    st[fd.KEY]["orphan_since"] = NOW
    st[fd.KEY]["unknown_escrow"] = [[NOW, "testnet", "0.05", MINER, NOW, NOW + 900]]
    rows = [{"channelId": CH2, "agent": ADDR, "miner": MINER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW - 50) * 1000}]
    cli = RecoverCLI(recover=_expired(CH2, 5 * 10 ** 16))
    t1 = NOW + fd.RECOVER_RETRY_SEC + 60
    step(st, cli, explorer=_ExplorerDown(), now=t1, own_channels_fn=_boom, chain_channels_fn=lambda a, w: rows)
    assert len(cli.recover_calls) == 1 and CH2 not in [p["channel"] for p in st[fd.KEY]["pending"]]


def test_recovery_batch_fits_the_time_left_in_the_run_instead_of_all_or_nothing():
    # 30/11: điều kiện tính cho cả 8 kênh (870 s) khi lượt đã đi ~380/1020 s -> không lấy lại kênh nào, không log.
    st = {}
    step(st, CLI(session=(None, "", "")))
    ids = ["0x" + f"{i:02x}" * 32 for i in range(1, 8)]
    rows = [{"channelId": c, "agent": ADDR, "miner": OTHER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW - 7200) * 1000}
            for c in ids]
    cli = RecoverCLI(recover={c: _expired(c, 5 * 10 ** 16)[c] for c in ids})
    logs = []
    t = [0.0]
    step(st, cli, explorer=_ExplorerDown(), now=NOW + 300, own_channels_fn=_boom, chain_channels_fn=lambda a, w: rows,
         deadline=150 + 90 * 3 + 30, clock=lambda: t[0], log=logs.append)
    sent = cli.recover_calls[0]["env"]["FLOP_RECOVER_CHANNELS"].split(",")
    assert len(sent) == 3 and set(sent) <= set(ids) and any("3/7" in m for m in logs)
    assert len([c for c in ids if fd._short(c) in st[fd.KEY]["done"]]) == 3


def test_miners_benched_for_our_runtime_incompatibility_are_released():
    st = {fd.KEY: {"miners": {fd._mkey(MINER): {"wait_until": NOW + 4 * 3600, "wait_why": "RUNTIME_INCOMPATIBLE",
                                                  "fail_streak": 3, "own_fail": NOW - 60}}}}
    cli = CLI()
    r = step(st, cli, now=NOW + 60)
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1 and not mst(st).get("fail_streak")


def test_orphan_found_and_refunded_releases_the_miner_hold_of_that_session():
    st = {}
    step(st, CLI(session=(None, "", "")))                                      # CLI bị ngắt: giữ miner 6 giờ
    assert mst(st)["unknown_until"] == NOW + fd.UNKNOWN_HOLD_SEC
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "escrow": str(5 * 10 ** 16), "openedAt": (NOW + 5) * 1000}]
    step(st, RecoverCLI(), explorer=_ExplorerDown(), now=NOW + 300, own_channels_fn=_boom, chain_channels_fn=lambda a, w: rows)
    assert st[fd.KEY]["pending"][0]["hold"] == NOW
    cli = RecoverCLI(recover=_expired(CH, 5 * 10 ** 16))
    r = step(st, cli, explorer=_ExplorerDown(), now=NOW + fd.RECOVER_AFTER_SEC + 60, own_channels_fn=_boom,
             chain_channels_fn=lambda a, w: rows)
    assert "unknown_until" not in mst(st) and r["outcome"] == "opened"           # miner dùng lại ngay trong lượt đó


def test_a_new_cli_image_clears_every_miner_failure_once():
    # 30/11: 5 miner nghỉ tới 4h vì client cũ ("session failed"), không phải vì miner.
    st = {fd.KEY: {"image": "ghcr.io/x/cli:old@sha256:" + "0" * 64, "wait_until": NOW + 3000, "wait_why": "CLI too old",
                   "miners": {fd._mkey(MINER): {"wait_until": NOW + 4 * 3600, "wait_why": "session failed",
                                                "fail_streak": 3, "own_fail": NOW - 60, "unknown_until": 0}}}}
    logs, cli = [], CLI()
    r = step(st, cli, now=NOW + 60, log=logs.append)
    assert r["outcome"] == "opened" and st[fd.KEY]["image"] == fd.DEFAULT_IMAGE and any("image CLI mới" in m for m in logs)
    st[fd.KEY]["miners"][fd._mkey(MINER)].update(wait_until=NOW + 9999, fail_streak=2)
    assert step(st, CLI(), now=NOW + 120)["outcome"] == "backoff"                    # cùng image: không xoá nữa


def test_channel_absent_on_chain_after_the_grace_is_dropped_and_frees_the_miner():
    # 30/11 09:07Z: "open submission outcome unknown" (kênh 0x940f…) — chain không có kênh -> trước đây chặn miner 48 giờ.
    st = _settle_unknown({})
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    cli = RecoverCLI(recover={CH2: {"state": "none", "action": "none"}})
    r = step(st, cli, explorer={}, now=t1)
    g = st[fd.KEY]
    assert len(cli.recover_calls) == 1 and fd._short(CH2) in g["done"] and g["stats"]["never_opened"] == 1
    assert CH2 not in [p["channel"] for p in g["pending"]] and "unknown_until" not in mst(st)
    assert r["outcome"] == "opened"                                            # miner dùng lại ngay


def test_cli_timeout_keeps_and_logs_what_the_cli_printed(monkeypatch):
    # 30/11: mọi phiên "quá 780s" mà agent vứt hết đầu ra CLI -> không chẩn đoán được.
    import subprocess

    def boom(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="flop", timeout=1, output=b"", stderr=b"opening channel\nturn 0 timed out after 60002ms\n")
    monkeypatch.setattr(fd.subprocess, "run", boom)
    rc, so, se = fd._run(["flop", "session", "run"], {}, 1)
    assert rc is None and "turn 0 timed out" in se
    logs = []
    step({}, CLI(session=(None, "", "waiting for miner ack\nturn 0 timed out after 60002ms")), log=logs.append)
    assert any("quá" in m and "turn 0 timed out" in m for m in logs)


# --- kiểm miner sẵn sàng trước phiên (miner_ready) -------------------------------------------------------------

GEN = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"


def _proof(miner=MINER, ready=True, gen=GEN, model="Qwen/Qwen3-8B"):
    return {"ready": ready, "account_id": "0x" + fg.account_pubkey(miner).hex(), "genesis_hash": gen,
            "model_identity": {"registry_model": model}}


def test_miner_ready_checks_ready_account_network_and_model():
    seen = []

    def post(url, body, timeout):
        seen.append((url, json.loads(body)))
        return 200, _proof()
    assert fd.miner_ready("https://m.example", MINER, model="qwen/qwen3-8b", genesis=GEN, post=post) == ""
    assert seen[0][0] == "https://m.example/session/info-proof" and len(seen[0][1]["challenge"]) == 64
    cases = [((200, _proof(ready=False)), "ready"), ((200, _proof(miner=OTHER)), "tài khoản"),
             ((200, _proof(gen="0x" + "11" * 32)), "genesis"), ((200, _proof(model="Qwen/Qwen3-4B")), "Qwen3-4B"),
             ((502, None), "HTTP 502")]
    for ans, why in cases:
        assert why in fd.miner_ready("https://m.example", MINER, model="qwen/qwen3-8b", genesis=GEN,
                                     post=lambda u, b, t, a=ans: a)

    def boom(url, body, timeout):
        raise TimeoutError("slow")
    assert "không trả lời" in fd.miner_ready("https://m.example", MINER, post=boom)


def test_a_miner_that_is_not_ready_is_skipped_without_a_session_or_a_fail_streak(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "1")
    cli, logs = MultiCLI(), []
    asked = []

    def ready(m):
        asked.append(m["miner"])
        return "miner báo chưa ready" if m["miner"] == MINER else ""
    st = {}
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), ready_fn=ready, log=logs.append)
    assert r["outcome"] == "opened" and MINER not in cli.miners() and len(cli.sessions()) == 1
    assert asked[0] == MINER and any("bỏ qua miner" in m for m in logs)
    assert mst(st)["wait_why"] == "not ready" and not mst(st).get("fail_streak")


def test_min_escrow_hint_recognises_network_minimum_only():
    assert fd.min_escrow_hint("EscrowBelowMinimum") == (True, None)
    ok, v = fd.min_escrow_hint("session escrow below network minimum 5000000000000000000")
    assert ok and v == 5
    ok, v = fd.min_escrow_hint("Escrow is below the minimum: min 3.5 FLOP")
    assert ok and v == Decimal("3.5")
    assert fd.min_escrow_hint("computeChannel.SessionBelowMinimum")[0]
    # Mức tối thiểu trong offer của MỘT miner: không phải lỗi của cả mạng.
    assert fd.min_escrow_hint("computeChannel.OfferEscrowBelowMinimum") == (False, None)
    assert fd.min_escrow_hint("Unsupported runtime spec version 1014043") == (False, None)
    assert fd.min_escrow_hint("insufficient balance") == (False, None)


def test_network_minimum_escrow_stops_the_run_alerts_once_and_blames_no_miner(monkeypatch, three_miners):
    # Flop Labs 01/12: "a higher minimum session size" sắp tới. Phiên 2.0 bị chain từ chối trước khi mở kênh.
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    err = json.dumps({"ok": False, "message": "computeChannel.EscrowBelowMinimum: session escrow below network minimum "
                                              "5000000000000000000"})
    cli = MultiCLI(by_miner={MINER: (1, "", err)})
    st, alerts = {}, []
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), alerts=alerts)
    g = st[fd.KEY]
    assert r["outcome"] == "escrow_below_min" and cli.miners() == [MINER]          # dừng ngay, miner khác cũng sẽ bị
    assert not mst(st).get("fail_streak") and not mst(st).get("wait_until")         # không chặn miner
    assert g["wait_until"] == NOW + fd.MIN_ESCROW_BACKOFF_SEC and g["day"]["escrow"] == 0
    assert len(alerts) == 1 and "tối thiểu ~5 FLOP" in alerts[0] and "FLOP_DIRECT_MAX_FLOP" in alerts[0]
    assert step(st, MultiCLI(), offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)["outcome"] == "backoff"
    cli2 = MultiCLI(by_miner={MINER: (1, "", err)})
    step(st, cli2, offers_fn=_offers_for(MINER, M2, M3), now=NOW + fd.MIN_ESCROW_BACKOFF_SEC + 60, alerts=alerts)
    assert len(alerts) == 1                                                          # báo một lần mỗi mức escrow
    assert "min_escrow_alerted" in fd.durable_view(g)


def test_one_miners_offer_minimum_is_not_a_network_minimum(monkeypatch, three_miners):
    err = json.dumps({"ok": False, "message": "computeChannel.OfferEscrowBelowMinimum"})
    cli = MultiCLI(by_miner={MINER: (1, "", err)})
    st, alerts = {}, []
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), alerts=alerts)
    assert r["outcome"] != "escrow_below_min" and not st[fd.KEY].get("min_escrow_alerted")


def test_own_history_is_recorded_and_blended_into_the_rate_tier():
    ms = {}
    fd.own_note(ms, M2, False, NOW - 600)
    fd.own_note(ms, M2, False, NOW - 300)
    st = ms[fd._mkey(M2)]
    assert fd.own_rate(st, NOW) == (0, 2)
    assert fd.own_rate(st, NOW + fd.OWN_HISTORY_SEC + 1) == (0, 0)            # quá 24 giờ: không tính
    for i in range(30):
        fd.own_note(ms, M2, True, NOW + i)
    assert len(ms[fd._mkey(M2)]["own_hist"]) == fd.OWN_HIST_KEEP


def test_miner_failing_for_our_wallet_drops_below_an_equal_network_rate(monkeypatch, three_miners):
    # Cả ba cùng tỉ lệ toàn mạng; ví mình vừa hỏng 0/2 với M3 và PAID 2/2 với M2 -> M2 trước, M3 sau MINER.
    def mk(paid, fail):
        return [_hce(100 + 60 * i) for i in range(paid)] + [_hce(2000 + 60 * i, "REFUNDED") for i in range(fail)]
    table = {MINER: mk(7, 3), M2: mk(7, 3), M3: mk(7, 3)}
    st = {fd.KEY: {"miners": {}}}
    ms = st[fd.KEY]["miners"]
    for t in (NOW - 900, NOW - 600):
        fd.own_note(ms, M3, False, t)
        fd.own_note(ms, M2, True, t)
    order = []
    for k in range(3):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table), now=NOW + 600 * k)
        order += cli.miners()
    assert order[0] == M2 and M3 not in order[:2]


def test_settled_and_refunded_channels_feed_own_history():
    g, ms = {"pending": [], "day": {}}, {}
    p = {"channel": CH, "miner": M2, "ts": NOW - 100, "max_flop": "2.0"}
    fd._close_refunded(g, ms, p, NOW)
    assert fd.own_rate(ms[fd._mkey(M2)], NOW) == (0, 1)


def test_miner_status_bad_only_flags_clear_failures():
    assert fd.miner_status_bad(None) == ""
    assert fd.miner_status_bad({"availability": "available", "isActive": True, "blacklisted": False}) == ""
    assert fd.miner_status_bad({"availability": "online"}) == ""
    assert fd.miner_status_bad({"availability": "offline"}).startswith("availability")
    assert fd.miner_status_bad({"blacklisted": True}) == "blacklisted"
    assert fd.miner_status_bad({"isActive": False}) == "không active"
    # Phiên bản worker cũ KHÔNG bị phạt (edge-12 tốt nhất chạy 0.1.537).
    assert fd.miner_status_bad({"availability": "available", "workerBuild": {"version": "0.1.537"}}) == ""


def test_offline_miner_on_the_explorer_goes_last(monkeypatch, three_miners):
    table = {MINER: [_hce(100)], M2: [_hce(120)], M3: [_hce(140)]}
    info = {MINER: {"availability": "offline"}, M2: {"availability": "available"}, M3: {"availability": "available"}}
    st, used, logs = {}, [], []
    for k in range(2):
        cli = MultiCLI()
        step(st, cli, offers_fn=_offers_for(MINER, M2, M3), miner_channels_fn=_health_fn(table),
             miner_info_fn=lambda m: info.get(m), now=NOW + 600 * k, log=logs.append)
        used += cli.miners()
    assert MINER not in used and any("availability=offline" in m for m in logs)


def test_orphan_missing_from_a_working_explorer_is_found_on_chain_after_a_while():
    # 01/12 15:35Z: force-open tới edge-12 mà miner không nhận (PendingAck) — explorer CHẠY nhưng 404 kênh này, nên kênh
    # mồ côi không bao giờ được tìm thấy: 2 FLOP khoá và trần ngày bị giữ. Nay: quá ORPHAN_CHAIN_AFTER_SEC thì đọc chain.
    st = {}
    step(st, CLI(session=(None, "", "")))                                      # CLI bị ngắt: không biết id kênh
    seen = []
    rows = [{"channelId": CH, "agent": ADDR, "miner": MINER, "escrow": str(2 * 10 ** 18), "openedAt": (NOW + 5) * 1000}]

    def chain(addr, wins):
        seen.append(wins)
        return rows
    step(st, CLI(), now=NOW + 60, own_channels_fn=lambda a: [], chain_channels_fn=chain)
    assert seen == []                                                          # còn mới: chờ explorer
    logs = []
    step(st, RecoverCLI(), now=NOW + fd.ORPHAN_CHAIN_AFTER_SEC + 60, own_channels_fn=lambda a: [],
         chain_channels_fn=chain, log=logs.append)
    assert len(seen) == 1 and any(a <= NOW + 5 <= b for a, b in seen[0])
    pend = [p for p in st[fd.KEY]["pending"] if p.get("channel") == CH]
    assert pend and "chain" in pend[0]["error"] and pend[0]["max_flop"] == "2"
    assert any("explorer không có kênh của phiên bị ngắt" in m for m in logs)


def test_failed_channel_recovery_starts_right_after_the_ack_deadline():
    # Chain cho expireForceOpen sau 600 block (~10 phút). Trước đây agent chỉ thử từ phút 20, cách 30 phút.
    assert fd.RECOVER_FIRST_SEC < fd.RECOVER_AFTER_SEC and 600 < fd.RECOVER_FIRST_SEC <= 720
    assert fd.RECOVER_RETRY_SEC <= 600
    st = _settle_unknown({})
    early = RecoverCLI(recover=_expired(CH2))
    step(st, early, explorer=_ExplorerDown(), now=NOW + 300, chain_channels_fn=lambda a, s: [])
    assert early.recover_calls == []                                           # trước hạn chót: chưa thử
    cli = RecoverCLI(recover=_expired(CH2))
    step(st, cli, explorer=_ExplorerDown(), now=NOW + fd.RECOVER_FIRST_SEC + 30, chain_channels_fn=lambda a, s: [])
    assert len(cli.recover_calls) == 1 and CH2 not in [p["channel"] for p in st[fd.KEY]["pending"]]


# --- cầu dao toàn ví (02/12: Flop Labs sắp cấm agent tự chọn miner trên testnet) ---------------------------------------

def _refuse_all():
    err = json.dumps({"ok": False, "code": "DIRECT_OPEN_DISABLED", "message": "self-selected miner not allowed"})
    return MultiCLI(by_miner={m: (1, "", err) for m in (MINER, M2, M3)})


def _clear_miner_waits(st):
    for v in st[fd.KEY]["miners"].values():
        v["wait_until"] = 0


def test_consecutive_failures_across_miners_trip_the_breaker(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    offers = _offers_for(MINER, M2, M3)
    st, alerts = {}, []
    cli = _refuse_all()
    step(st, cli, offers_fn=offers, alerts=alerts)
    assert len(cli.sessions()) == 3 and st[fd.KEY]["fail_run"]["n"] == 3 and not alerts    # 3 < 4: chưa ngắt
    _clear_miner_waits(st)
    cli = _refuse_all()
    r = step(st, cli, offers_fn=offers, alerts=alerts, now=NOW + 300)
    g = st[fd.KEY]
    assert r["outcome"] == "fail_breaker" and len(cli.sessions()) == 1                     # ngắt ngay phiên thứ 4
    assert g["wait_why"] == "fail breaker" and g["wait_until"] == NOW + 300 + fd.FAIL_BREAKER_HOLD_SEC
    assert len(alerts) == 1 and "LIỀN thất bại" in alerts[0] and "self-selected" in alerts[0]
    assert "fail_run" in fd.durable_view(g)                                                 # sống qua mất cache
    _clear_miner_waits(st)
    assert step(st, MultiCLI(), offers_fn=offers, now=NOW + 600)["outcome"] == "backoff"   # không mở kênh nào
    # Hết giờ nghỉ: thử MỘT phiên, vẫn lỗi -> ngắt lại, nghỉ gấp đôi, báo lần nữa.
    t = g["wait_until"] + 1
    _clear_miner_waits(st)
    cli = _refuse_all()
    r = step(st, cli, offers_fn=offers, alerts=alerts, now=t)
    assert r["outcome"] == "fail_breaker" and len(cli.sessions()) == 1 and len(alerts) == 2
    assert st[fd.KEY]["wait_until"] == t + 2 * fd.FAIL_BREAKER_HOLD_SEC
    # Lần sau thành công -> gỡ hẳn.
    t = st[fd.KEY]["wait_until"] + 1
    _clear_miner_waits(st)
    r = step(st, MultiCLI(), offers_fn=offers, now=t)
    assert r["outcome"] == "opened" and "fail_run" not in st[fd.KEY]


def test_breaker_ignores_failures_of_a_single_miner():
    err = (1, "", json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "no answer"}))
    st, t, alerts = {}, NOW, []
    for _ in range(6):
        r = step(st, CLI(session=err), now=t, alerts=alerts)
        assert r["outcome"] == "error"
        t = mst(st)["wait_until"] + 1
    assert st[fd.KEY]["fail_run"]["n"] == 6 and st[fd.KEY].get("wait_why") != "fail breaker" and not alerts


def test_breaker_can_be_turned_off(monkeypatch, three_miners):
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_RUN", "3")
    monkeypatch.setenv("FLOP_DIRECT_FAIL_BREAKER", "0")
    st = {}
    step(st, _refuse_all(), offers_fn=_offers_for(MINER, M2, M3))
    _clear_miner_waits(st)
    cli = _refuse_all()
    r = step(st, cli, offers_fn=_offers_for(MINER, M2, M3), now=NOW + 300)
    assert len(cli.sessions()) == 3 and r["outcome"] != "fail_breaker" and st[fd.KEY].get("wait_why") != "fail breaker"


def test_a_refunded_session_counts_but_a_failed_channel_is_not_counted_twice():
    g, ms = {"stats": {}}, {}
    fd._close_refunded(g, ms, {"channel": CH, "ts": NOW, "miner": MINER, "max_flop": "2"}, NOW)
    assert g["fail_run"]["n"] == 1
    fd._close_refunded(g, ms, {"channel": CH2, "ts": NOW, "miner": M2, "max_flop": "2", "error": "ack timeout"}, NOW)
    assert g["fail_run"]["n"] == 1


# --- phí mạng theo độ tắc: mở kênh lúc phí thấp, escrow chừa đủ phí ---------------------------------------

def _fixed_auto(monkeypatch, max_flop="10"):
    monkeypatch.setenv("FLOP_DIRECT_VIA", "auto")
    monkeypatch.setenv("FLOP_DIRECT_ALLOW_FORCE", "on")
    monkeypatch.setenv("FLOP_DIRECT_MAX_FLOP", max_flop)


def _escrow(cli):
    cmd = cli.sessions()[0]["cmd"]
    return cmd[cmd.index("--max-flop") + 1]


def _paying(t):
    """Explorer: kênh gần nhất của miner (mở lúc t - 10 phút) đã PAID — miner đủ tin để ÉP mở lúc phí cao."""
    return lambda m: [_row("0x" + "cd" * 32, miner=m, opened=t - 600)]


def test_high_network_fee_waits_then_opens_after_the_wait_limit(monkeypatch):
    _fixed_auto(monkeypatch)
    cli, st = CLI(), {}
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30)
    assert r["outcome"] == "fee_wait" and "2.500" in r["reason"] and cli.sessions() == []
    assert st[fd.KEY]["fee_wait"]["since"] == NOW
    later = NOW + fd.DEFAULT_FEE_WAIT_H * 3600 - 60
    assert step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=later)["outcome"] == "fee_wait"
    t = NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=t, miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1
    assert st[fd.KEY]["fee_wait"]["since"] == NOW                         # mốc chu kỳ giữ tới khi tiền mới về


def test_low_network_fee_opens_at_once(monkeypatch):
    _fixed_auto(monkeypatch)
    cli = CLI()
    assert step({}, cli, fee_fn=lambda: 0.05, balance_fn=lambda a: 30)["outcome"] == "opened"
    assert _escrow(cli) == "10"


def _fees(*vals):
    """fee_fn trả lần lượt từng giá trị (lần cuối lặp lại); phần tử là Exception thì ném ra."""
    seq = list(vals)
    def fn():
        v = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(v, Exception):
            raise v
        return v
    return fn


def test_fee_is_read_again_right_before_opening_and_a_jump_skips_the_run(monkeypatch):
    # 05/12: phí <= 0.6 lúc đọc thì ~60 giây sau trung vị đã 1.69 — chốt phí đọc trước khi chọn miner/nạp khoá.
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    cli, st = CLI(), {}
    r = step(st, cli, fee_fn=_fees(0.5, 1.8), balance_fn=lambda a: 30)
    assert r["outcome"] == "fee_wait" and "1.800" in r["reason"] and cli.sessions() == []
    assert st[fd.KEY]["fee_wait"]["since"] == NOW and st[fd.KEY]["fee_wait"]["fee"] == 1.8
    assert st[fd.KEY].get("day", {}).get("escrow", 0) == 0           # trần ngày không bị giữ chỗ
    # Lượt sau: phí vẫn thấp lúc đọc lại -> mở; đồng hồ chờ giữ mốc cũ cho tới khi mở được.
    r = step(st, cli, fee_fn=_fees(0.5, 0.6), balance_fn=lambda a: 30, now=NOW + 300)
    assert r["outcome"] == "opened" and r["fee_recheck"] == 0.6 and len(cli.sessions()) == 1


def test_fee_recheck_keeps_the_wait_clock_so_the_forced_open_still_happens(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    cli, st = CLI(), {}
    assert step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30)["outcome"] == "fee_wait"
    assert step(st, cli, fee_fn=_fees(0.5, 2.0), balance_fn=lambda a: 30, now=NOW + 3600)["outcome"] == "fee_wait"
    assert st[fd.KEY]["fee_wait"]["since"] == NOW
    # Hết giờ chờ: ép mở — phí vẫn cao (không nhảy thêm) thì vẫn mở.
    t = NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=t, miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and r["fee_recheck"] == 2.5 and len(cli.sessions()) == 1


def test_fee_recheck_reader_error_or_gate_off_still_opens(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(0.5, RuntimeError("rpc")), balance_fn=lambda a: 30)
    assert r["outcome"] == "opened" and "fee_recheck" not in r
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")                   # 0 = không chờ phí thấp: nhích nhẹ vẫn mở
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(0.5, 0.6), balance_fn=lambda a: 30)
    assert r["outcome"] == "opened" and r["fee_recheck"] == 0.6


def test_next_days_faucet_starts_a_fresh_fee_wait_instead_of_forcing_at_once(monkeypatch):
    # Phiên PAID để lại ~1.2 FLOP trong ví (phần chừa phí). Trước đây mốc chờ đặt lúc đó (phí cao, "đã chi trong chu
    # kỳ") nằm lại tới hôm sau: 20-24h sau phiên báo fee_stuck (watchdog cảnh báo sai), faucet về là ép mở NGAY lúc
    # phí cao — chốt phí vô tác dụng từ ngày thứ hai.
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    st, cli = {}, CLI()
    assert step(st, cli, fee_fn=lambda: 0.5, balance_fn=lambda a: 10.41)["outcome"] == "opened"
    left = 10.41 - float(_escrow(cli)) - 0.6
    seen = set()
    for k in range(1, 48):                                                  # mỗi 30 phút tới trước lúc faucet về
        st[fd.KEY].pop("wait_until", None)
        r = step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: left, now=NOW + k * 1800)
        seen.add(r["outcome"])
        assert st[fd.KEY]["fee_wait"]["since"] == NOW                       # chu kỳ đã chi: không ép, không fee_stuck
    assert seen == {"fee_wait"}
    t_faucet = NOW + 24 * 3600
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: left + 10, now=t_faucet)
    assert r["outcome"] == "fee_wait" and cli.sessions() == [] and st[fd.KEY]["fee_wait"]["since"] == t_faucet
    later = t_faucet + fd.DEFAULT_FEE_WAIT_H * 3600 - 300
    assert step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: left + 10, now=later)["outcome"] == "fee_wait"
    cli, t = CLI(), t_faucet + fd.DEFAULT_FEE_WAIT_H * 3600
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: left + 10, now=t, miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1           # vẫn ép mở sau đủ giờ chờ của chu kỳ mới


def test_escrow_shrinks_to_what_is_left_after_the_fee(monkeypatch):
    # 04/12: ví 10.41 FLOP, phí ~2.5: escrow cố định 10 không mở được (thiếu tiền trả phí) -> mở với phần còn lại,
    # sau khi chừa cả phí MỞ lẫn phí HOÀN (kênh hỏng thì ví vẫn trả được giao dịch lấy lại escrow).
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")                   # không chờ: chỉ kiểm phần thu escrow
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 10.41)
    assert r["outcome"] == "opened" and _escrow(cli) == "1.88"        # 10.41 - 0.15 - 2.5 x 1.25 - 2.5 x 1.4 x 1.5


def test_no_funds_does_not_start_the_fee_wait_clock(monkeypatch):
    _fixed_auto(monkeypatch)
    cli, st = CLI(), {fd.KEY: {"fee_wait": {"since": NOW - 30 * 3600}}}
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 0.4)
    assert r["outcome"] == "low_balance" and cli.sessions() == [] and "fee_wait" not in st[fd.KEY]
    # Faucet về: giờ chờ tính từ lúc này, không mở ngay chỉ vì mốc cũ.
    assert step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 10.4, now=NOW + 300)["outcome"] == "fee_wait"


def test_fee_gate_can_be_turned_off_and_survives_a_bad_fee_reader(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")
    assert step({}, CLI(), fee_fn=lambda: 5, balance_fn=lambda a: 80)["outcome"] == "opened"
    monkeypatch.delenv("FLOP_DIRECT_FEE_MAX")

    def boom():
        raise RuntimeError("rpc down")
    cli = CLI()
    assert step({}, cli, fee_fn=boom, balance_fn=lambda a: 30)["outcome"] == "opened" and _escrow(cli) == "10"


def test_chain_open_fee_reads_the_fee_multiplier():
    mult = 240 * 10 ** 18                                              # FixedU128 = 240.0
    raw = "0x" + mult.to_bytes(16, "little").hex()
    seen = []

    def call(method, params):
        seen.append((method, params))
        return raw
    fee = fd.chain_open_fee(call)
    assert seen == [("state_getStorage", [fd.FEE_MULT_KEY])] and abs(float(fee) - 240 * float(fd.FEE_PER_MULT)) < 1e-9
    assert fd.chain_open_fee(lambda m, p: None) is None and fd.chain_open_fee(lambda m, p: "0x") is None


def test_escrow_always_leaves_the_refund_fee_in_the_wallet(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0")
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")
    for fee, bal in ((0.05, 10.41), (1.2, 10.41), (2.5, 12)):
        cli = CLI()
        assert step({}, cli, fee_fn=lambda f=fee: f, balance_fn=lambda a, b=bal: b)["outcome"] == "opened"
        left = bal - float(_escrow(cli)) - fee * float(fd.FEE_SAFETY)
        assert left >= fee * float(fd.REFUND_FEE_RATIO) - 1e-9          # vẫn trả được timeout khi kênh hỏng


def test_too_little_left_after_both_fees_waits_instead_of_reporting_no_funds(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 4.75, balance_fn=lambda a: 10.41)
    assert r["outcome"] == "fee_wait" and "chờ phí xuống" in r["reason"] and cli.sessions() == []


def test_fee_wait_clock_starts_when_the_faucet_lands_even_if_fees_are_unaffordable(monkeypatch):
    # Phí cao tới mức chừa phí xong không đủ một phiên: vẫn là "có tiền, chờ phí" — đồng hồ 12h chạy từ lúc faucet về.
    _fixed_auto(monkeypatch)
    cli, st = CLI(), {}
    assert step(st, cli, fee_fn=lambda: 4.75, balance_fn=lambda a: 10.41)["outcome"] == "fee_wait"
    assert st[fd.KEY]["fee_wait"]["since"] == NOW
    r = step(st, cli, fee_fn=lambda: 1.0, balance_fn=lambda a: 10.41, now=NOW + 3600)
    assert r["outcome"] == "fee_wait" and st[fd.KEY]["fee_wait"]["since"] == NOW
    t = NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    r = step(st, cli, fee_fn=lambda: 1.0, balance_fn=lambda a: 10.41, now=t, miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1


def test_empty_wallet_after_a_successful_session_is_waiting_for_the_faucet(monkeypatch):
    _fixed_auto(monkeypatch)
    st = {}
    assert step(st, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 10.41)["outcome"] == "opened"
    r = step(st, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 0.41, now=NOW + 3600)
    assert r["outcome"] == "faucet_wait"                                      # watchdog: đúng thiết kế
    r = step(st, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 0.41, now=NOW + fd.FAUCET_CYCLE_SEC + 60)
    assert r["outcome"] == "low_balance"                                      # quá một chu kỳ mà vẫn cạn: báo


def test_fee_reader_outage_reuses_the_last_reading(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")
    st = {}
    step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: 0.3)              # chỉ ghi số đọc
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: None, balance_fn=lambda a: 10.41, now=NOW + 600)
    assert r["outcome"] == "opened" and _escrow(cli) == "1.88"                # như khi đọc được phí 2.5
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: None, balance_fn=lambda a: 30, now=NOW + fd.FEE_LAST_MAX_AGE_SEC + 700)
    assert r["outcome"] == "opened" and _escrow(cli) == "10"                  # số đọc quá cũ: không dùng


def test_watchdog_treats_waiting_for_fees_or_faucet_as_by_design():
    import flop_watchdog as wd
    for outcome in ("fee_wait", "faucet_wait"):
        st = {}
        for i in range(10):
            w = wd.observe_direct(st, {"outcome": outcome, "settled": 0}, now=NOW + i * 300, network="testnet")
            assert w["alert"] is None
    st = {}
    alerts = [wd.observe_direct(st, {"outcome": "low_balance", "settled": 0}, now=NOW + i * 300,
                                network="testnet")["alert"] for i in range(6)]
    assert alerts[-1]


def test_a_failed_forced_session_does_not_restart_the_fee_wait_clock(monkeypatch):
    _fixed_auto(monkeypatch)
    err = json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "miner refused"})
    st, t_force = {}, NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    assert step(st, CLI(), fee_fn=lambda: 1.0, balance_fn=lambda a: 30)["outcome"] == "fee_wait"
    step(st, CLI(session=(1, "", err)), fee_fn=lambda: 1.0, balance_fn=lambda a: 30, now=t_force,
         miner_channels_fn=_paying(t_force))
    assert st[fd.KEY]["fee_wait"]["since"] == NOW                           # vẫn quá hạn: lượt sau thử tiếp
    st[fd.KEY]["miners"] = {}                                                 # bỏ nghỉ theo miner để thấy cổng phí
    st[fd.KEY].pop("wait_until", None)
    r = step(st, CLI(), fee_fn=lambda: 1.0, balance_fn=lambda a: 29, now=t_force + 600,
             miner_channels_fn=_paying(t_force + 600))
    assert r["outcome"] == "opened" and st[fd.KEY]["fee_wait"]["since"] == NOW


def test_leftover_after_a_paid_session_waits_for_low_fees_without_forcing(monkeypatch):
    _fixed_auto(monkeypatch)
    st = {}
    assert step(st, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 30)["outcome"] == "opened"
    later = NOW + fd.DEFAULT_FEE_WAIT_H * 3600 + 3600                          # quá hạn chờ nhưng < 20h từ phiên OK
    st[fd.KEY].setdefault("fee_wait", {"since": NOW + 60})
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: 1.0, balance_fn=lambda a: 20, now=later)
    assert r["outcome"] == "fee_wait" and "đã chi" in r["reason"] and cli.sessions() == []


def test_a_session_that_ends_refunded_does_not_count_as_this_cycles_spend(monkeypatch):
    # CLI báo xong nhưng kênh rốt cuộc bị HOÀN: chu kỳ faucet chưa có chi -> hết hạn chờ thì vẫn ép mở.
    _fixed_auto(monkeypatch)
    st = {}
    assert step(st, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 30)["outcome"] == "opened"
    assert fd.cycle_spent(st[fd.KEY], st[fd.KEY]["miners"], NOW + 60, 20 * 3600)   # còn chờ đối soát
    st[fd.KEY]["fee_wait"] = {"since": NOW + 120}
    t = NOW + 120 + fd.DEFAULT_FEE_WAIT_H * 3600
    refunded = {CH: {"agent": ADDR, "status": "timedout", "paymentStatus": "REFUNDED", "observationHead": "finalized",
                     "escrow": str(10 * 10 ** 18)}}
    cli = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    st[fd.KEY].pop("wait_until", None)
    st[fd.KEY].pop("fail_run", None)
    r = step(st, cli, explorer=refunded, fee_fn=lambda: 1.0, balance_fn=lambda a: 30, now=t)
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1


def test_unaffordable_fees_for_most_of_a_cycle_raise_fee_stuck(monkeypatch):
    _fixed_auto(monkeypatch)
    st = {}
    assert step(st, CLI(), fee_fn=lambda: 4.75, balance_fn=lambda a: 10.41)["outcome"] == "fee_wait"
    r = step(st, CLI(), fee_fn=lambda: 4.75, balance_fn=lambda a: 10.41, now=NOW + fd.FEE_STUCK_SEC)
    assert r["outcome"] == "fee_stuck"
    import flop_watchdog as wd
    w = {}
    alerts = [wd.observe_direct(w, {"outcome": "fee_stuck", "settled": 0}, now=NOW + i * 300,
                                network="testnet")["alert"] for i in range(6)]
    assert alerts[-1]                                                         # không trung tính: báo động


def test_max_flop_is_a_ceiling_one_session_takes_what_the_wallet_has(monkeypatch):
    _fixed_auto(monkeypatch, "20")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    cli = CLI()
    assert step({}, cli, fee_fn=lambda: 0.05, balance_fn=lambda a: 10.41)["outcome"] == "opened"
    assert _escrow(cli) == "10.09"                                    # 10.41 - 0.15 - 0.05 x 1.25 - 0.05 x 1.4 x 1.5
    cli = CLI()
    assert step({}, cli, fee_fn=lambda: 0.05, balance_fn=lambda a: 25)["outcome"] == "opened"
    assert _escrow(cli) == "20"                                       # có dư (phần chừa hôm trước): gom vào một phiên


def test_fixed_escrow_fits_the_rest_of_the_daily_cap_instead_of_skipping(monkeypatch):
    # Một ngày UTC đã có phiên 10 (vd. phiên mở muộn của chu kỳ trước), trần 24: phiên kế còn 14 — trước đây với
    # MAX_FLOP 20 bị chặn hẳn (daily_cap) và chu kỳ faucet đó không có chi.
    _fixed_auto(monkeypatch, "20")
    monkeypatch.setenv("FLOP_DIRECT_MAX_PER_DAY", "24")
    day = time.strftime("%Y-%m-%d", time.gmtime(NOW))
    st = {fd.KEY: {"day": {"day": day, "escrow": 10.0}}}
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: 0.05, balance_fn=lambda a: 40)
    assert r["outcome"] == "opened" and _escrow(cli) == "14"
    cli = CLI()
    r = step({fd.KEY: {"day": {"day": day, "escrow": 23.8}}}, cli, fee_fn=lambda: 0.05, balance_fn=lambda a: 40)
    assert r["outcome"] == "daily_cap" and cli.sessions() == []      # còn 0.2 < phiên tối thiểu 0.5


def test_low_balance_message_names_the_minimum_session_not_the_ceiling(monkeypatch):
    _fixed_auto(monkeypatch, "20")
    r = step({}, CLI(), fee_fn=lambda: 0.05, balance_fn=lambda a: 0.4)
    assert r["outcome"] == "low_balance" and "< 0.5 FLOP" in r["reason"] and "20 FLOP" not in r["reason"]


def test_a_refunded_session_does_not_restart_the_cycle_clock(monkeypatch):
    # 05/12: ép mở lúc 12h, kênh rồi bị HOÀN -> trước đây đồng hồ chờ tính lại từ lúc hoàn và ép lại ~24h sau faucet
    # (quá giờ faucet lần sau: faucet chỉ cấp lại khi đã chi). Nay mốc chu kỳ giữ nguyên: lượt sau ép lại ngay.
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    st, t_force = {}, NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    assert step(st, CLI(), fee_fn=lambda: 1.0, balance_fn=lambda a: 10.41)["outcome"] == "fee_wait"
    cli = CLI()
    assert step(st, cli, fee_fn=lambda: 1.0, balance_fn=lambda a: 10.41, now=t_force,
                miner_channels_fn=_paying(t_force))["outcome"] == "opened"
    refunded = {CH: {"agent": ADDR, "status": "timedout", "paymentStatus": "REFUNDED", "observationHead": "finalized",
                     "escrow": str(int(Decimal(_escrow(cli)) * 10 ** 18))}}
    st[fd.KEY].pop("wait_until", None)
    st[fd.KEY].pop("fail_run", None)
    cli = CLI(session=(0, json.dumps({"ok": True, "channel": CH2}), ""))
    r = step(st, cli, explorer=refunded, fee_fn=lambda: 1.0, balance_fn=lambda a: 9.41, now=t_force + 1800,
             miner_channels_fn=_paying(t_force + 1800))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1 and st[fd.KEY]["fee_wait"]["since"] == NOW


def test_spent_cycle_with_no_new_faucet_for_too_long_raises_faucet_late(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    st = {}
    assert step(st, CLI(), fee_fn=lambda: 0.5, balance_fn=lambda a: 10.41)["outcome"] == "opened"
    r = step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: 1.2, now=NOW + fd.FAUCET_LATE_SEC - 600)
    assert r["outcome"] == "fee_wait"
    r = step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: 1.2, now=NOW + fd.FAUCET_LATE_SEC)
    assert r["outcome"] == "faucet_late" and "faucet" in r["reason"]


# --- 05/12 bản fork: ép mở lúc phí cao (FEE_WAIT_H=0), phí nhảy lúc gửi, miner không xác nhận, hoàn còn đắt hơn ---------

def test_forced_open_skips_the_run_when_the_fee_jumps_past_the_reserved_margin(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    st, t = {}, NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    assert step(st, CLI(), fee_fn=lambda: 2.7, balance_fn=lambda a: 30)["outcome"] == "fee_wait"
    cli = CLI()
    r = step(st, cli, fee_fn=_fees(2.7, 5.0), balance_fn=lambda a: 30, now=t, miner_channels_fn=_paying(t))
    assert r["outcome"] == "fee_wait" and "5.000" in r["reason"] and cli.sessions() == []
    assert st[fd.KEY]["fee_wait"]["since"] == NOW                          # đồng hồ chờ giữ nguyên: lượt sau tính lại
    cli = CLI()                                                             # nhích trong biên FEE_SAFETY: vẫn ép mở
    r = step(st, cli, fee_fn=_fees(2.7, 3.0), balance_fn=lambda a: 30, now=t + 300, miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1


def test_gate_off_also_skips_the_run_on_a_fee_jump(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0")
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(0.5, 9.0), balance_fn=lambda a: 30)
    assert r["outcome"] == "fee_wait" and cli.sessions() == []


def test_forced_open_only_uses_a_miner_whose_latest_channel_paid(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    st, t = {}, NOW + fd.DEFAULT_FEE_WAIT_H * 3600
    assert step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: 30)["outcome"] == "fee_wait"
    refunded = lambda m: [_row("0x" + "cd" * 32, miner=m, opened=t - 300, status="REFUNDED"),
                          _row("0x" + "ce" * 32, miner=m, opened=t - 3600)]
    for fn in (refunded, lambda m: [], None):                               # vừa hoàn / chưa có kênh / không chấm được
        cli = CLI()
        kw = {} if fn is None else {"miner_channels_fn": fn}
        r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=t, **kw)
        assert r["outcome"] == "fee_wait" and "PAID" in r["reason"] and cli.sessions() == []
    late = NOW + fd.FEE_STUCK_SEC
    r = step(st, CLI(), fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=late, miner_channels_fn=refunded)
    assert r["outcome"] == "fee_stuck"                                       # kẹt lâu: watchdog phải báo
    cli = CLI()
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=late, miner_channels_fn=_paying(late))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1


def test_low_fee_open_still_tries_any_miner(monkeypatch):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "0.7")
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 0.5, balance_fn=lambda a: 30, miner_channels_fn=lambda m: [])
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1


def test_escrow_recovery_waits_while_the_refund_fee_exceeds_what_comes_back():
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0]["max_flop"] = "1.58"
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    logs = []
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    r = step(st, cli, explorer={CH2: _locked()}, now=t1, fee_fn=lambda: 2.37, log=logs.append)
    assert cli.recover_calls == [] and r["recover_held"] == 1
    assert any("hoãn lấy lại escrow" in m for m in logs)
    assert [p["channel"] for p in st[fd.KEY]["pending"]] == [CH2] and not st[fd.KEY]["pending"][0].get("rec_tries")
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    step(st, cli, explorer={CH2: _locked()}, now=t1 + fd.RECOVER_RETRY_SEC, fee_fn=lambda: 0.5)
    assert len(cli.recover_calls) == 1                                       # phí hoàn ~0.7 x 1.5 < 1.58: lấy lại


def test_escrow_recovery_without_a_fee_reading_is_unchanged():
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0]["max_flop"] = "1.58"
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    step(st, cli, explorer={CH2: _locked()}, now=NOW + fd.RECOVER_AFTER_SEC + 60,
         fee_fn=lambda: (_ for _ in ()).throw(RuntimeError("rpc")))
    assert len(cli.recover_calls) == 1


# --- FLOP_DIRECT_REFUND_RESERVE: bật/tắt phần chừa phí hoàn ---------------------------------------------------------------

@pytest.mark.parametrize("val,want", [("", "2.1"), ("on", "2.1"), ("ON", "2.1"), ("off", "0"), ("0", "0"),
                                      ("1.4", "1.4"), ("-1", "2.1"), ("abc", "2.1"), ("nan", "2.1"), ("99", "2.1")])
def test_refund_reserve_setting_parses_on_off_and_a_multiple(monkeypatch, val, want):
    monkeypatch.setenv("FLOP_DIRECT_REFUND_RESERVE", val)
    assert fd.refund_reserve_ratio() == Decimal(want)


def _escrow_with_reserve(monkeypatch, setting, bal=3.07, fee=1.3):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "1.3")
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.2")
    if setting is not None:
        monkeypatch.setenv("FLOP_DIRECT_REFUND_RESERVE", setting)
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: fee, balance_fn=lambda a: bal)
    return r, cli


def test_refund_reserve_on_by_default_blocks_a_small_wallet(monkeypatch):
    r, cli = _escrow_with_reserve(monkeypatch, None)
    assert r["outcome"] == "fee_wait" and cli.sessions() == [] and "refund_reserve" not in r


def test_refund_reserve_off_opens_with_only_the_open_fee_kept_back(monkeypatch):
    r, cli = _escrow_with_reserve(monkeypatch, "off")
    # 3.07 - 0.2 - 1.3 x 1.25 = 1.245 -> 1.24
    assert r["outcome"] == "opened" and _escrow(cli) == "1.24" and r["refund_reserve"] == 0.0


def test_refund_reserve_multiple_sizes_the_escrow(monkeypatch):
    r, cli = _escrow_with_reserve(monkeypatch, "1.4", bal=10.41)
    # 10.41 - 0.2 - 1.3 x (1.25 + 1.4) = 6.765 -> 6.76
    assert r["outcome"] == "opened" and _escrow(cli) == "6.76" and r["refund_reserve"] == 1.4


def test_workflow_passes_the_refund_reserve_variable():
    wf = open(os.path.join(os.path.dirname(__file__), ".github", "workflows", "agent_cron.yml"), encoding="utf-8").read()
    assert "FLOP_DIRECT_REFUND_RESERVE: ${{ vars.FLOP_DIRECT_REFUND_RESERVE }}" in wf


# --- canh phí trong lượt (FLOP_DIRECT_FEE_WATCH_SEC) ------------------------------------------------------------------

class _FakeTime:
    """Đồng hồ giả cho vòng canh phí: sleep() đẩy giờ, không chờ thật."""
    def __init__(self, t=float(NOW)):
        self.t, self.slept = t, 0.0

    def clock(self):
        return self.t

    def sleep(self, dt):
        self.t += dt
        self.slept += dt


def _watch(monkeypatch, sec="240", fmax="1.3", reserve="1.4"):
    _fixed_auto(monkeypatch)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", fmax)
    monkeypatch.setenv("FLOP_DIRECT_FEE_RESERVE", "0.15")
    monkeypatch.setenv("FLOP_DIRECT_REFUND_RESERVE", reserve)
    monkeypatch.setenv("FLOP_DIRECT_FEE_WATCH_SEC", sec)
    return _FakeTime()


def test_fee_watch_setting(monkeypatch):
    for val, want in (("", 240), ("0", 0), ("90", 90), ("600", 600), ("601", 240), ("-1", 240), ("x", 240)):
        monkeypatch.setenv("FLOP_DIRECT_FEE_WATCH_SEC", val)
        assert fd.fee_watch_sec() == want


def test_high_fee_run_watches_and_opens_the_moment_the_fee_dips(monkeypatch):
    ft, logs = _watch(monkeypatch), []
    # chốt 7.5 (cao), các lần đọc dồn: cao... rồi 1.0 ở lần thứ 30 (~58 s)
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(7.5, *([7.5] * 29), 1.0, 9.0), balance_fn=lambda a: 10.41,
             clock=ft.clock, sleep=ft.sleep, log=logs.append)
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1
    # escrow chừa phí theo TRẦN 1.3: 10.41 - 0.15 - 1.3 x (1.25 + 1.4) = 6.815 -> 6.81
    assert _escrow(cli) == "6.81"
    assert r["fee_recheck"] == 1.0 and r["fee_watch"]["basis"] == 1.3 and r["fee_watch"]["low"] == 1.0
    assert 55 <= ft.slept <= 62
    assert any("canh phí tối đa" in m for m in logs) and any("phí xuống ~1.000" in m for m in logs)


def test_watch_ends_without_a_dip_keeps_the_wait_clock_and_reports_the_lowest_fee(monkeypatch):
    ft = _watch(monkeypatch, sec="60")
    st, cli = {}, CLI()
    r = step(st, cli, fee_fn=_fees(7.5, 3.0, 2.2, 5.0), balance_fn=lambda a: 10.41, clock=ft.clock, sleep=ft.sleep)
    assert r["outcome"] == "fee_wait" and cli.sessions() == []
    assert "canh phí" in r["reason"] and "~2.200" in r["reason"] and r["fee_watch"]["low"] == 2.2
    assert 58 <= ft.slept <= 60 and st[fd.KEY]["fee_wait"]["since"] == NOW


def test_watch_never_runs_into_the_time_the_session_needs(monkeypatch):
    ft = _watch(monkeypatch, sec="600")
    cli = CLI()
    deadline = NOW + 900
    r = step({}, cli, fee_fn=lambda: 7.5, balance_fn=lambda a: 10.41, clock=ft.clock, sleep=ft.sleep,
             deadline=deadline)
    assert r["outcome"] == "fee_wait" and cli.sessions() == []
    assert 0 < ft.slept and ft.t <= deadline - fd.config()[0]["timeout"] - 30


def test_watch_with_fee_reader_errors_does_not_open_blind(monkeypatch):
    ft = _watch(monkeypatch, sec="20")
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(7.5, RuntimeError("rpc")), balance_fn=lambda a: 10.41,
             clock=ft.clock, sleep=ft.sleep)
    assert r["outcome"] == "fee_wait" and cli.sessions() == []


def test_watch_off_keeps_the_old_single_read_behaviour(monkeypatch):
    ft = _watch(monkeypatch, sec="0")
    cli = CLI()
    r = step({}, cli, fee_fn=_fees(7.5, 1.0), balance_fn=lambda a: 10.41, clock=ft.clock, sleep=ft.sleep)
    assert r["outcome"] == "fee_wait" and cli.sessions() == [] and ft.slept == 0 and "fee_watch" not in r


def test_low_fee_at_the_gate_still_opens_without_waiting(monkeypatch):
    ft = _watch(monkeypatch)
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 1.0, balance_fn=lambda a: 10.41, clock=ft.clock, sleep=ft.sleep)
    assert r["outcome"] == "opened" and ft.slept == 0
    # escrow theo phí THẬT khi phí đã thấp: 10.41 - 0.15 - 1.0 x 2.65 = 7.61
    assert _escrow(cli) == "7.61"


def test_forced_open_after_the_wait_limit_does_not_watch(monkeypatch):
    ft = _watch(monkeypatch)
    st, t = {}, NOW + 12 * 3600
    monkeypatch.setenv("FLOP_DIRECT_FEE_WAIT_H", "12")
    step(st, CLI(), fee_fn=lambda: 7.5, balance_fn=lambda a: 30, clock=ft.clock, sleep=ft.sleep)
    cli, ft2 = CLI(), _FakeTime(float(t))
    r = step(st, cli, fee_fn=lambda: 2.5, balance_fn=lambda a: 30, now=t, clock=ft2.clock, sleep=ft2.sleep,
             miner_channels_fn=_paying(t))
    assert r["outcome"] == "opened" and ft2.slept == 0 and "fee_watch" not in r


def test_tiny_wallet_still_waits_even_with_watch(monkeypatch):
    ft = _watch(monkeypatch)
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 7.5, balance_fn=lambda a: 3.07, clock=ft.clock, sleep=ft.sleep)
    assert r["outcome"] == "fee_wait" and cli.sessions() == [] and ft.slept == 0


def test_workflow_passes_the_fee_watch_variable():
    wf = open(os.path.join(os.path.dirname(__file__), ".github", "workflows", "agent_cron.yml"), encoding="utf-8").read()
    assert "FLOP_DIRECT_FEE_WATCH_SEC: ${{ vars.FLOP_DIRECT_FEE_WATCH_SEC }}" in wf


# --- sàn escrow theo miner (suy từ kênh PAID) + phí hoàn tính theo hệ số phí ------------------------------------------

def _paid_rows(m, *escrows, t=NOW):
    return [dict(_row("0x" + f"{i + 1:02x}" * 32, miner=m, opened=t - 600 * (i + 1)), escrow=str(int(Decimal(e) * 10 ** 18)))
            for i, e in enumerate(escrows)]


def test_paid_escrow_floor_needs_enough_paid_channels():
    rows = _paid_rows(MINER, "4.5", "5", "8.2")
    assert fd.paid_escrow_floor(rows) == Decimal("4.5")
    assert fd.paid_escrow_floor(rows[:2]) is None                            # ít kênh PAID: chưa đủ để suy sàn
    rows.append(dict(rows[0], escrow=str(10 ** 18), paymentStatus="REFUNDED"))
    assert fd.paid_escrow_floor(rows) == Decimal("4.5")                      # kênh hỏng không hạ sàn
    assert fd.paid_escrow_floor(None) is None and fd.paid_escrow_floor(["x", {}]) is None


def _two_miners(monkeypatch, max_flop="3"):
    _fixed_auto(monkeypatch, max_flop)
    monkeypatch.setenv("FLOP_DIRECT_FEE_MAX", "1.3")
    monkeypatch.delenv("FLOP_DIRECT_MINER", raising=False)
    monkeypatch.delenv("FLOP_DIRECT_ENDPOINT", raising=False)
    monkeypatch.setenv("FLOP_DIRECT_MINERS", f"{MINER} https://a.example;{M2} https://b.example")


def test_miner_below_its_paid_escrow_floor_is_skipped_for_one_that_accepts(monkeypatch):
    _two_miners(monkeypatch)
    rows = {MINER: _paid_rows(MINER, "4.5", "4.5", "6"), M2: _paid_rows(M2, "2.2", "3", "5")}
    cli, logs = CLI(), []
    r = step({}, cli, fee_fn=lambda: 0.5, balance_fn=lambda a: 30, miner_channels_fn=lambda m: rows.get(m, []),
             log=logs.append)
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1
    assert M2 in cli.sessions()[0]["cmd"] and MINER not in cli.sessions()[0]["cmd"]
    assert any("bỏ qua miner này" in m for m in logs)


def test_all_miners_above_the_escrow_waits_without_opening(monkeypatch):
    _two_miners(monkeypatch)
    rows = {m: _paid_rows(m, "4.5", "5", "6") for m in (MINER, M2)}
    cli, st = CLI(), {}
    r = step(st, cli, fee_fn=lambda: 0.5, balance_fn=lambda a: 30, miner_channels_fn=lambda m: rows.get(m, []))
    assert r["outcome"] == "fee_wait" and "tối thiểu" in r["reason"] and cli.sessions() == []
    g = st[fd.KEY]
    assert not any((g["miners"].get(fd._mkey(m)) or {}).get("wait_until") for m in (MINER, M2))   # không phạt miner


def test_no_floor_data_still_opens(monkeypatch):
    _two_miners(monkeypatch, max_flop="1")
    cli = CLI()
    r = step({}, cli, fee_fn=lambda: 0.5, balance_fn=lambda a: 30, miner_channels_fn=lambda m: _paid_rows(m, "4.5", "5"))
    assert r["outcome"] == "opened" and len(cli.sessions()) == 1           # 2 kênh PAID: chưa đủ suy sàn -> mở như cũ


def test_escrow_recovery_refund_fee_follows_the_fee_multiplier_not_the_open_fee(monkeypatch):
    monkeypatch.setenv("FLOP_DIRECT_FEE_PER_MULT", "0.00792")
    st = _settle_unknown({})
    st[fd.KEY]["pending"][0]["max_flop"] = "3.3"
    t1 = NOW + fd.RECOVER_AFTER_SEC + 60
    logs = []
    cli = RecoverCLI(recover={CH2: {"state": "open", "action": "timeout", "ok": True, "tx": "0xt1", "refunded": "1"}})
    r = step(st, cli, explorer={CH2: _locked()}, now=t1, fee_fn=lambda: 1.2, log=logs.append)
    # phí mở 1.2 / 0.00792 = hệ số ~151.5 -> phí hoàn ~2.27; cần escrow >= 3.41 (x1.5). Cách cũ (1.2 x 1.4 = 1.68 -> 2.52)
    # sẽ lấy lại kênh 3.3 và mất ~2.27 phí cho 3.3.
    assert cli.recover_calls == [] and r["recover_held"] == 1
    assert any("~2.273" in m for m in logs)


class _Resp:
    def __init__(self, code, headers=None):
        self.status_code, self.headers = code, headers or {}


def test_rpc_post_retries_intermittent_429_then_succeeds():
    # RPC công khai 10/12: 429 chập chờn (429 rồi 3 giây sau 200) -> thử lại thay vì bỏ cả lượt.
    seq, naps = iter([_Resp(429), _Resp(429, {"Retry-After": "2"}), _Resp(200)]), []
    r = ac._rpc_post_retry_429("https://rpc", {"m": 1}, 5, sleep=naps.append, post=lambda *a, **k: next(seq))
    assert r.status_code == 200 and naps == [3, 2.0]


def test_rpc_post_gives_up_after_bounded_tries_and_caps_waits():
    calls, naps = [], []

    def post(*a, **k):
        calls.append(1)
        return _Resp(429, {"Retry-After": "3600"})
    r = ac._rpc_post_retry_429("https://rpc", {}, 5, sleep=naps.append, post=post)
    assert r.status_code == 429 and len(calls) == ac.RPC_429_TRIES
    assert naps == [ac.RPC_429_WAIT_MAX] * (ac.RPC_429_TRIES - 1)


def test_rpc_post_does_not_retry_other_errors():
    calls = []

    def post(*a, **k):
        calls.append(1)
        return _Resp(503)
    assert ac._rpc_post_retry_429("https://rpc", {}, 5, sleep=lambda s: 1 / 0, post=post).status_code == 503
    assert len(calls) == 1
