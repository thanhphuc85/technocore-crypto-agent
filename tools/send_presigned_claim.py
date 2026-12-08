"""Gửi MỘT yêu cầu xin faucet testnet đã ký sẵn (tools/presign_faucet.py) khi tới giờ — chạy theo lịch trên máy nhà.

Không cần seed. Mỗi lần chạy (Task Scheduler mỗi 30 phút):
1. Chưa tới `next_ts` (24 giờ sau lần nhận gần nhất, hoặc giờ faucet hẹn) -> thoát ngay, KHÔNG gọi faucet.
2. Ví đã nhận faucet trong 24 giờ qua (xem giao dịch ví trên explorer, kể cả nhận thủ công / agent nhận) -> hẹn
   24 giờ sau khoản đó, thoát.
3. Faucet phải báo đúng testnet + genesis và đang mở (/chain, /limits); không thì hẹn 30 phút.
4. Gửi chữ ký: nonce đang dở (lần trước lỗi tạm thời) dùng LẠI — faucet hứa cùng nonce không trả hai lần; không có thì
   lấy khung đã tới giờ gần nhất chưa dùng, nonce CAO HƠN mọi nonce đã dùng. 5xx / chưa rõ kết quả -> thử lại mỗi 20
   giây, tối đa 15 lần (~5 phút), giữ nonce. `faucet_busy` -> nonce đó xong (không trả gì), chờ `retryAfterSeconds`
   rồi dùng khung kế tiếp (nonce cao hơn). Kết quả cuối: cấp -> hẹn 24 giờ; từ chối -> bỏ nonce đó, hẹn đúng giờ faucet
   báo (không báo: 1 giờ với `transfer_failed`, 2 giờ với `agent_spend_missing`, 429 -> 1 giờ, còn lại 6 giờ).
   Không bao giờ gõ lặp khi bị từ chối (hướng dẫn chính thức: "Never retry a refusal in a loop").

Cách chạy:  python tools/send_presigned_claim.py   (mặc định đọc %USERPROFILE%\\.flop-faucet\\faucet_presigned.json)
Trạng thái lưu cạnh file chữ ký (faucet_presigned_state.json). Đặt lịch: tools/install_faucet_task.ps1.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests  # noqa: E402

import flop_agent_claim as fac  # noqa: E402
from claim_faucet import UA, http_get, http_post  # noqa: E402

DEFAULT_FILE = Path(os.environ.get("USERPROFILE") or Path.home()) / ".flop-faucet" / "faucet_presigned.json"
EXPLORER = "https://testnet.flopscan.io"
TRIES = 15
PAUSE_SEC = 20
CLOSED_WAIT = 1800
TRANSIENT_WAIT = 900
# Faucet vẫn bận sau một đợt TRIES x PAUSE_SEC (~5 phút): hẹn lại tính từ ĐẦU đợt -> nghỉ ~20 phút giữa các đợt.
# KHÔNG rút ngắn: 02/12 thử 300 (gửi liên tục nhịp 20 giây) -> 32 POST trong ~15 phút thì Cloudflare 429 và bắt
# nghỉ 1 giờ; 03/12 với 900 (nghỉ ~10 phút) -> 15 + 7 = 22 POST trong ~18 phút cũng bị 429. Mỗi lần 429 mất 1 giờ,
# đắt hơn nhiều so với chờ thêm 10 phút. Cũng KHÔNG tăng TRIES: một đợt 20 POST liền (~7 phút) đã sát ngưỡng chặn.
BUSY_WAIT = 1500
STALE_SLOT_SEC = 6 * 3600          # khung đã quá giờ lâu hơn chừng này thì bỏ qua (dùng khung mới hơn)
# Cloudflare trước faucet chặn theo IP (429 trang HTML, "error code: 1015") khi gửi dày: KHÔNG phải faucet từ chối
# (yêu cầu chưa tới faucet) -> giữ nguyên nonce, nghỉ chừng này rồi thử lại. Testnet 01/12 08:38Z: faucet trả 503
# "Faucet busy; retry with the same nonce" + Retry-After 1, nhưng thử lại sau ~1 giây thì lần thứ 4 đã bị Cloudflare
# 429 -> nhịp 20 giây giữ nguyên.
EDGE_LIMIT_WAIT = 900
# Giờ hẹn sau khi bị Cloudflare chặn tính từ LÚC BỊ CHẶN (đầu lượt + các lần nghỉ đã ngủ) cộng biên này. 02/12: chặn lúc
# 10:44:55Z (Retry-After 1 giờ) nhưng hẹn tính từ đầu lượt 10:44:30 -> 11:44:31 gửi sớm 24 giây, lại bị 429.
EDGE_MARGIN_SEC = 60
# Hướng dẫn chính thức (flop.network/llms.txt, mục "Get Testnet FLOP", 08/12): "A `faucet_busy` refusal means nothing
# was paid. A full queue can [...] withdraw an unsigned grant and record its nonce as failed. Wait `retryAfterSeconds`,
# then sign a higher nonce." -> faucet_busy là kết quả CUỐI của nonce đó: không gửi lại cùng nonce (có thể đã bị ghi
# hỏng -> lần gửi lại bị coi là từ chối, nghỉ tới 6 giờ). Khung ký sẵn cách nhau 1 giờ -> nonce cao hơn kế tiếp tới
# giờ sau tối đa 1 giờ. "`transfer_failed` is final and unpaid: sign a higher nonce" -> khung kế tiếp (1 giờ).
# `agent_spend_missing` (lần nhận trước chưa chi cho miner): agent thường chi ngay sau khi nhận -> 2 giờ, tối đa ~12
# lần/ngày nếu agent kẹt, thay vì 6 giờ.
REFUSE_WAIT_BY_REASON = {"transfer_failed": 3600, "agent_spend_missing": 2 * 3600}


def wallet_txs(address: str):
    for i in range(3):
        try:
            r = requests.get(f"{EXPLORER}/api/accounts/{address}/transactions", params={"limit": "50"},
                             headers={"User-Agent": UA}, timeout=20)
            if r.status_code < 500:
                r.raise_for_status()
                d = r.json()
                d = d.get("data") if isinstance(d, dict) else d
                return d if isinstance(d, list) else []
        except requests.RequestException:
            pass
        time.sleep(2 * (i + 1))
    return None                                      # không đọc được: không kết luận gì


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _nonce_int(n) -> int:
    try:
        return int(str(n))
    except (TypeError, ValueError):
        return -1


def _max_nonce(nonces) -> int:
    return max((_nonce_int(n) for n in nonces), default=-1)


def _next_slot_ts(doc: dict, after_nonce) -> int:
    """Giờ tới hạn của khung ký sẵn sớm nhất có nonce cao hơn `after_nonce`; hết khung -> 0."""
    floor = _nonce_int(after_nonce)
    later = [int(c.get("not_before") or 0) for c in doc.get("claims") or []
             if isinstance(c, dict) and _nonce_int(c.get("nonce")) > floor]
    return min(later) if later else 0


def pick(doc: dict, state: dict, now: float):
    """Chữ ký sẽ gửi: nonce đang dở nếu có; không thì khung đã tới giờ (không quá STALE_SLOT_SEC) mới nhất chưa dùng."""
    claims = [c for c in doc.get("claims") or [] if isinstance(c, dict)]
    pend = state.get("pending")
    if pend:
        for c in claims:
            if c.get("nonce") == pend:
                return c
    used = set(state.get("used") or [])
    floor = _max_nonce(used)                          # faucet: nonce mới phải CAO HƠN nonce đã gửi trước đó
    due = [c for c in claims if c.get("nonce") not in used and _nonce_int(c.get("nonce")) > floor
           and now - STALE_SLOT_SEC <= int(c.get("not_before") or 0) <= now]
    return max(due, key=lambda c: int(c["not_before"])) if due else None


def run(doc: dict, state: dict, now: float, *, get=http_get, post=http_post, txs_fn=wallet_txs, sleep=time.sleep,
        log=print) -> str:
    """Một lượt; sửa `state` tại chỗ; trả kết quả ngắn."""
    addr, gen = doc.get("address") or "", str(doc.get("genesis") or "").lower()
    if now < int(state.get("next_ts") or 0):
        return "wait"
    txs = txs_fn(addr)
    if txs is not None:
        recent = [g for g in fac.incoming_grants(txs, addr) if now - g["ts"] < fac.DAY and fac.MIN_GRANT <= g["amount"] <= fac.MAX_AMOUNT]
        if recent:
            last = max(g["ts"] for g in recent)
            state["next_ts"] = last + fac.DAY + 120
            state["last_ok_ts"] = max(int(state.get("last_ok_ts") or 0), last)
            state.pop("pending", None)
            return "already-granted"
    base = fac.base_url()
    try:
        cs, chain = get(f"{base}/chain")
        ls, lim = get(f"{base}/limits")
    except Exception as e:
        state["next_ts"] = now + TRANSIENT_WAIT
        return f"error-read:{type(e).__name__}"
    chain = chain if isinstance(chain, dict) else {}
    if cs != 200 or chain.get("network") != "testnet" or str(chain.get("genesisHash") or "").lower() != gen \
            or gen != fac.expected_genesis():
        state["next_ts"] = now + 3600
        return "chain-mismatch"                       # chữ ký chỉ hợp lệ cho đúng genesis đã ký
    fau = (lim or {}).get("faucet") if isinstance(lim, dict) else None
    fau = fau if isinstance(fau, dict) else {}
    path = ((fau.get("agent") or {}) if isinstance(fau.get("agent"), dict) else {}).get("claimPath")
    if ls != 200 or fau.get("status") != "open" or not isinstance(path, str) or not path.startswith("/"):
        state["next_ts"] = now + CLOSED_WAIT
        return f"faucet-closed:{fau.get('status')}"
    c = pick(doc, state, now)
    if c is None:
        left = sum(1 for x in doc.get("claims") or [] if int(x.get("not_before") or 0) > now)
        state["next_ts"] = now + CLOSED_WAIT
        return "no-signature" if left else "no-signature:file-exhausted"
    state["pending"] = c["nonce"]
    queued = False
    slept = 0                                           # giây đã ngủ trong lượt (giờ thật = now + slept)
    for i in range(TRIES):
        try:
            st, body, hdr = post(f"{base}{path}", {"address": addr, "nonce": c["nonce"], "signature": c["signature"]})
        except Exception as e:
            st, body, hdr = 0, {"reason": type(e).__name__}, {}
        edge = not isinstance(body, dict)               # không phải JSON của faucet (trang lỗi của Cloudflare)
        body = body if isinstance(body, dict) else {}
        reason = str(body.get("reason") or "")[:60]
        detail = reason or str(body.get("error") or "")[:60]   # faucet 01/12 trả {"error": "Faucet busy; ..."}
        wait = fac._wait_s(hdr, body)
        if st == 200 and body.get("success") is True:
            state.setdefault("used", []).append(c["nonce"])
            state.pop("pending", None)
            state["last_ok_ts"] = int(now)
            state["next_ts"] = int(now) + fac.DAY + 120
            state["last_tx"] = str(body.get("txHash") or "")[:80]
            return f"claimed:{state['last_tx'][:18]}"
        queued = queued or reason == "grant_pending"
        if reason == "faucet_busy" and not edge:
            # Kết quả cuối, KHÔNG trả gì: bỏ nonce này, chờ giờ faucet báo rồi dùng khung kế tiếp (nonce cao hơn).
            state.setdefault("used", []).append(c["nonce"])
            state.pop("pending", None)
            nxt = _next_slot_ts(doc, c["nonce"])
            state["next_ts"] = max(now + slept + max(wait or 0, PAUSE_SEC), nxt) if nxt else now + CLOSED_WAIT
            state["last_refusal"] = f"{st}:faucet_busy"
            return "busy-new-nonce"
        if st == 429 and edge:
            # Cloudflare chặn tần suất theo IP: yêu cầu chưa tới faucet -> giữ nonce đang dở, nghỉ rồi thử lại.
            # Nếu faucet thật ra đã cấp (grant_pending trước đó), lượt sau thấy khoản nhận trên explorer.
            state["next_ts"] = now + slept + max(EDGE_LIMIT_WAIT, wait or 0) + EDGE_MARGIN_SEC
            state["last_refusal"] = "429:edge-rate-limit"
            return "edge-rate-limited:429"
        if st >= 500 or st == 0 or reason in ("retry_later", "indexer_unavailable", "grant_pending"):
            log(f"[{i + 1}/{TRIES}] faucet bận ({st} {detail}) — chờ {PAUSE_SEC}s, giữ nguyên nonce")
            if i < TRIES - 1:
                sleep(PAUSE_SEC)
                slept += PAUSE_SEC
            continue
        # Kết quả cuối (4xx): nonce này xong; hẹn đúng giờ faucet báo, không có thì 1 giờ (429) hoặc 6 giờ.
        state.setdefault("used", []).append(c["nonce"])
        state.pop("pending", None)
        if queued and st in (409, 429):
            # Faucet đã NHẬN yêu cầu này (grant_pending: đang xếp hàng cấp) rồi chặn gửi lại: coi là ĐÃ NHẬN, xin lại sau
            # 24 giờ. Testnet 30/11 07:04Z: grant_pending x3 rồi 429 -> 10 FLOP về ví 07:05Z, nhưng lịch coi là bị từ
            # chối và sẽ xin lại (bị từ chối) mỗi giờ suốt 24 giờ.
            state["last_ok_ts"] = int(now)
            state["next_ts"] = int(now) + fac.DAY + 120
            state["last_refusal"] = f"{st}:{reason} (sau grant_pending)"
            return f"granted-queued:{st}"
        dflt = REFUSE_WAIT_BY_REASON.get(reason) or (3600 if st == 429 else fac.REFUSE_MIN)
        state["next_ts"] = now + (max(60, wait) if wait is not None else dflt)
        state["last_refusal"] = f"{st}:{reason}"
        return f"refused:{st}:{reason}"
    state["next_ts"] = now + BUSY_WAIT                # vẫn bận sau ~5 phút: lượt lịch sau thử lại CÙNG nonce
    return "busy-retry-later"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Gửi một yêu cầu faucet đã ký sẵn khi tới giờ.")
    ap.add_argument("--file", default=str(DEFAULT_FILE))
    args = ap.parse_args(argv)
    f = Path(args.file)
    doc = _load(f, None)
    if not isinstance(doc, dict) or not doc.get("claims"):
        print(f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())} chưa có chữ ký ký sẵn ở {f} — chạy tools/presign_faucet.py")
        return 1
    sf = f.with_name(f.stem + "_state.json")
    state = _load(sf, {})
    state = state if isinstance(state, dict) else {}
    out = run(doc, state, time.time())
    state["used"] = list(state.get("used") or [])[-400:]
    state["last_outcome"], state["at"] = out, int(time.time())
    _save(sf, state)
    nxt = int(state.get("next_ts") or 0)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())} {out}"
          + (f" | lần sau ~{time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(nxt))}" if nxt else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
