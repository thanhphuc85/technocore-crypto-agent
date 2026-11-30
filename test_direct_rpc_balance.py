"""agent_cron.direct_rpc_free_balance: số dư khả dụng đọc thẳng chain khi explorer sập (30/11)."""
from decimal import Decimal

import agent_cron as ac
import flop_gateway as fg

ADDR = fg.ss58_encode(bytes([5]) * 32)


def _account(free, frozen=0, reserved=0):
    head = (7).to_bytes(4, "little") + bytes(12)                      # nonce, consumers, providers, sufficients
    data = b"".join(v.to_bytes(16, "little") for v in (free, reserved, frozen)) + bytes(16)
    return "0x" + (head + data).hex()


def test_reads_free_minus_frozen_from_system_account():
    seen = []

    def call(method, params):
        seen.append((method, params))
        return _account(15 * 10 ** 18 + 80745115945 * 10 ** 6, frozen=10 ** 18)
    v = ac.direct_rpc_free_balance(call, ADDR)
    assert v == Decimal("14.080745115945")
    method, params = seen[0]
    assert method == "state_getStorage" and params[0].startswith("0x26aa394eea5630e07c48ae0c9558cef7")
    assert params[0].endswith(fg.account_pubkey(ADDR).hex())


def test_unknown_or_broken_answers_are_none_not_zero():
    assert ac.direct_rpc_free_balance(lambda m, p: None, ADDR) is None             # tài khoản không tồn tại
    assert ac.direct_rpc_free_balance(lambda m, p: "0x1234", ADDR) is None
    assert ac.direct_rpc_free_balance(lambda m, p: (_ for _ in ()).throw(ValueError("rpc")), ADDR) is None
    assert ac.direct_rpc_free_balance(lambda m, p: _account(0), "not-an-address") is None
