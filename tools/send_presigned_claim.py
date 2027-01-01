"""Gửi MỘT yêu cầu xin faucet testnet đã ký sẵn (tools/presign_faucet.py) khi tới giờ — chạy theo lịch trên máy nhà.

Không cần seed. Mỗi lần chạy (Task Scheduler mỗi 5 phút; mỗi 20 phút một đợt gửi, xem HOME_WINDOW):
1. Chưa tới `next_ts` (giờ hẹn: REFILL_RETRY sau lần nhận, hoặc giờ faucet hẹn) -> thoát ngay, KHÔNG gọi faucet.
2. LUẬT MỚI (faucet.flop.network, 11/12): "Qualifying refills have no address cooldown" — nạp lại cần >= 0.425 FLOP
   minerPaid đã chốt SAU lần nhận trước, nhận 2x số đã chi (tối thiểu 10, trần 1000 / 24 giờ cuộn). Ví đã nhận trong 24
   giờ qua (giao dịch ví trên explorer, kể cả agent nhận) -> chỉ đọc explorer xem đã chi đủ chưa; chưa đủ -> hẹn
   SPEND_WAIT, KHÔNG gọi faucet (không tiêu khung chữ ký, không bị từ chối). Không đọc được explorer -> vẫn xin
   (faucet tự quyết).
3. Faucet phải báo đúng testnet + genesis và đang mở (/chain, /limits); không thì hẹn 30 phút.
4. Gửi chữ ký: nonce đang dở (lần trước lỗi tạm thời) dùng LẠI — faucet hứa cùng nonce không trả hai lần; không có thì
   lấy khung đã tới giờ gần nhất chưa dùng, nonce CAO HƠN mọi nonce đã dùng. Faucet bận / 5xx -> thử lại mỗi 20 giây (faucet hẹn trên 60 giây: chờ đủ giờ hẹn),
   tối đa 30 lần (tới hết khung của máy nhà, ~9 phút), giữ nonce; vẫn bận -> nghỉ ~20 phút rồi đợt sau. Kết quả cuối: cấp -> hẹn 24 giờ; từ chối
   -> bỏ nonce đó, hẹn đúng giờ faucet báo (không báo: 1 phút với `transfer_failed`, 30 phút với `agent_spend_missing`,
   429 -> 1 giờ, nonce từng bị bận -> ~20 phút rồi dùng khung kế tiếp, còn lại 6 giờ).
   Không bao giờ gõ lặp khi bị từ chối (hướng dẫn chính thức: "Never retry a refusal in a loop").
5. Làn bất đồng bộ (faucet /chain báo `asyncClaims: true`, từ 10/12): gửi kèm "async": true; faucet trả 202 + biên
   nhận -> hỏi GET <claimPath>/status (biên nhận ở header Authorization, không in ra log) tới khi included / finalized
   (đã nhận) hoặc transfer_failed (hỏng thật). 5xx không kèm lý do đó = chưa rõ: giữ biên nhận, hỏi lại tối đa
   fac.UNCLEAR_MAX rồi gửi lại cùng nonce. Chưa xong trong lượt -> lưu biên nhận, lượt lịch sau hỏi tiếp, không gửi lại.

6. Gửi ĐỒNG BỘ (từ 26/12, mặc định; FLOP_FAUCET_SYNC=off trên máy = quay về mục 5): không kèm "async", faucet giữ kết nối
   tới khi trả xong nên chờ tới fac.SYNC_POST_TIMEOUT. Hết giờ chờ -> xem ví trước, chưa có tiền mới gửi lại cùng nonce.
   502 không kèm lý do -> lượt sau, đọc được ví mà chưa có tiền thì dùng chữ ký mới hơn.

Cách chạy:  python tools/send_presigned_claim.py   (mặc định đọc %USERPROFILE%\\.flop-faucet\\faucet_presigned.json)
Trạng thái lưu cạnh file chữ ký (faucet_presigned_state.json). Đặt lịch: tools/install_faucet_task.ps1.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests  # noqa: E402

import flop_agent_claim as fac  # noqa: E402
import flop_gateway  # noqa: E402
from claim_faucet import UA, http_get, http_post  # noqa: E402

DEFAULT_FILE = Path(os.environ.get("USERPROFILE") or Path.home()) / ".flop-faucet" / "faucet_presigned.json"
EXPLORER = "https://testnet.flopscan.io"
TRIES = 30                         # chủ ví 25/12 22h25 VN, trước 15; làn Actions cũng tối đa 30 từ 26/12 (fac.BUSY_TRIES_MAX). Khung 1-11 dừng
                                   # đợt trước: mỗi lần gửi mất ~23 giây kể cả chờ trả lời nên thực tế ~24 lần mỗi đợt
PAUSE_SEC = fac.BUSY_PAUSE_SEC     # ít nhất 20 giây một lần; từ 30/12 chờ đúng số giây faucet hẹn (fac.busy_pause); đợt mỗi 20 phút (khung giờ)
CLOSED_WAIT = 1800
TRANSIENT_WAIT = 900
# Faucet vẫn bận sau một đợt (tối đa TRIES lần, cách nhau PAUSE_SEC, dừng khi hết khung, ~9 phút): hẹn lại 20 phút tính từ ĐẦU đợt (chủ ví chọn 13/12 tối;
# đợt ~24 POST / 20 phút: hơn mức 22 POST / 18 phút từng bị chặn bên dưới, nhưng 25/12 gửi 96 POST / giờ (~32 / 20 phút) không bị chặn).
# KHÔNG rút ngắn: 02/12 thử 300 (gửi liên tục nhịp 20 giây) -> 32 POST trong ~15 phút thì Cloudflare 429 và bắt
# nghỉ 1 giờ; 03/12 với 900 (nghỉ ~10 phút) -> 15 + 7 = 22 POST trong ~18 phút cũng bị 429. Mỗi lần 429 mất 1 giờ,
# đắt hơn nhiều so với chờ thêm 10 phút. Bị 429 lại (nhật ký ghi "edge-rate-limited") thì trả TRIES về 15.
BUSY_WAIT = 1200
# KHUNG GIỜ (chủ ví 13/12, đổi 23/12, xem flop_agent_claim.claim_window): máy nhà chỉ GỬI yêu cầu xin ở phút 1..11 của mỗi chu kỳ
# 20 phút (UTC) — tác vụ phải chạy ở :01:29 / :21:29 / :41:29 (~24 lần gửi trước khi khung hết); chữ ký sẵn :04/:24/:44Z (ký lại 14/12) luôn rơi vào khung
# này. Làn Actions dùng phần còn lại (Variable FLOP_FAUCET_CLAIM_WINDOW=11-1). Biến môi trường cùng tên trên máy đổi được.
# CANH LIÊN TỤC (chủ ví dùng ngày 25/12, tối 25/12 bỏ, quay về hai làn so le): đo từng phút 24 giờ, faucet chỉ phát ~9% thời gian, đa số đợt 1-5 phút, và khung 1-11
# chỉ phủ 43% số đó. "all" = mỗi lượt canh /limits gần trọn 20 phút, lượt sau nối ngay; faucet mở mới gửi. Làn Actions phải
# TẮT (Variable FLOP_FAUCET_AGENT_CLAIM=off), không thì hai làn đè nonce nhau. Muốn dùng lại: đặt FLOP_FAUCET_CLAIM_WINDOW=all trên máy.
# 27/12 (chủ ví: làm theo cách của github.com/kriptolia/flop-agent): mặc định CANH LIÊN TỤC, chờ đúng số giây faucet hẹn, đơn async, giữ đơn
# qua 502 (home_keep). Làn Actions vẫn để làm dự phòng khi máy tắt: mỗi giờ hai làn chỉ lọt cửa chưa tới 1 lần nên hiếm khi đè nhau, và
# bị 409 thì đã có đường dùng chữ ký mới hơn. Về lại cách cũ: đặt trên máy FLOP_FAUCET_CLAIM_WINDOW=1-11, FLOP_FAUCET_SYNC=on, FLOP_FAUCET_KEEP_CLAIM=off.
# 28/12 (chủ ví): VỀ LẠI CÁCH 26/12 = khung 1-11, gửi ĐỒNG BỘ, không giữ đơn qua 502; làn Actions cũng đồng bộ, khung 11-1. Đo trên ví này:
# đồng bộ 26/12 09:23Z - 27/12 08:51Z: 10 đơn được nhận, 4 có tiền (41 FLOP / 23,5 giờ); async + giữ đơn 27/12 08:51Z - 28/12 03:37Z:
# ~10 lần được nhận, 1 có tiền (10 FLOP / 19 giờ). Muốn chạy kiểu kia: trên máy FLOP_FAUCET_CLAIM_WINDOW=all, FLOP_FAUCET_SYNC=off,
# FLOP_FAUCET_KEEP_CLAIM=on.
# 30/12 (chủ ví: "xin faucet giống github.com/QuyTu9868/Flop_network, chỉ chạy ở máy nhà, tắt làn github"): CHỈ MÁY NHÀ, CANH LIÊN TỤC
# ("all"), gửi đồng bộ, mỗi lần gửi cách nhau ít nhất WATCH_MIN = 60 giây (như vòng `node farm.mjs; sleep 60` của họ), lâu hơn nếu faucet hẹn.
# Khác họ: vẫn chỉ gửi khi /limits báo đang nhận đơn. Làn Actions TẮT (Variable FLOP_FAUCET_AGENT_CLAIM=off). Về lại hai làn so le:
# HOME_WINDOW = "1-11", FLOP_FAUCET_AGENT_CLAIM=on.
# 30/12 chiều (chủ ví: "sửa lại xin faucet giống github.com/kriptolia/flop-agent", bản 0.1.30): vẫn CHỈ MÁY NHÀ, đơn ASYNC (biến
# FLOP_FAUCET_SYNC=off trên máy). Nhịp như claimPace của họ: "đầy ở cổng" (faucet_busy + queue "busy", đơn chưa tới faucet) -> gửi lại ĐÚNG
# đơn cũ sau đúng số giây faucet hẹn, ít nhất EDGE_BUSY_MIN; mọi trả lời khác -> ít nhất WATCH_MIN. `transfer_failed` ->
# 1 phút sau ký số mới (trước: nghỉ 1 giờ). Khác họ: faucet hẹn quá 60 giây vẫn chờ đủ (họ chỉ chờ 60); chỉ gửi khi /limits báo đang nhận; biên nhận 502 thì đổi chữ ký sau RENEW_AFTER, không đợi 5 phút.
# 30/12 tối (chủ ví duyệt): (1) xin cả khi phiên đang chạy; (2) GIỮ ĐƠN qua 502 không lý do như llms.txt ("If ... its answer or body is lost, the
# outcome is unknown: keep the nonce"), bỏ sau fac.HOLD_502_SEC. Trước đó đổi chữ ký sau 1-8 phút: 5 đơn được nhận sáng 30/12 đều bị bỏ như vậy.
# Làn Actions phải đi cùng (KEEP_CLAIM=on, SYNC=off: hai làn chung một đơn), không thì số mới của nó làm hỏng đơn máy nhà đang giữ.
# 31/12 (chủ ví: "làm đi" = về lại cách 29/12, lần cuối còn ra tiền): khung 1-11, gửi ĐỒNG BỘ (biến FLOP_FAUCET_SYNC trên máy
# phải khác off), không giữ đơn qua 502, 20 giây một lần (faucet hẹn trên 60 giây mới chờ đủ), gửi ngay khi mở. Làn Actions: SYNC=on,
# KEEP_CLAIM=off, khung 11-1, mỗi làn một đơn riêng. Từ 30/12 00:11Z (async, giữ đơn, canh liên tục) tới 31/12 01:30Z: 0 lần ra tiền.
HOME_WINDOW = "1-11"
WATCH_SEC = 1150                   # xong trước lượt lịch sau đúng 20 phút (tác vụ 5 phút một lần, bỏ qua khi lượt cũ còn chạy)
WATCH_POLL_SEC = 5                  # chủ ví 25/12 (trước 15): faucet đóng thì đọc /limits mỗi 5 giây để gửi sớm khi mở lại; chỉ đọc, KHÔNG gửi thêm đơn
# 25/12 chiều (chủ ví): faucet còn mở thì cứ gửi tiếp, mỗi lần chờ đúng số giây faucet hẹn (thường 20-36), KHÔNG còn trần số lần mỗi 20 phút.
# Không hẹn: PAUSE_SEC. Hẹn dưới WATCH_MIN: WATCH_MIN (khoảng nghỉ mỗi IP faucet công bố, ipCooldownMs). Dày hơn các mức từng bị Cloudflare chặn
# (31 lần / 20 phút ngày 02/12, 22 lần / 18 phút ngày 03/12): bị 429 thì nghỉ đúng giờ được hẹn (thường 1 giờ) rồi mới gửi lại; số lần
# gửi trong giờ gần nhất được ghi vào nhật ký để biết ngưỡng.
WATCH_MIN = 60                     # 30/12 (trước 10): ~60 lần gửi / giờ khi faucet mở, dưới mức 96 / giờ từng gửi không bị chặn (25/12)
EDGE_BUSY_MIN = 10                  # "đầy ở cổng": 10 giây = khoảng nghỉ mỗi IP faucet công bố; faucet không hẹn thì WATCH_MIN
WATCH_TRIES = 200                  # chỉ để vòng lặp có điểm dừng; WATCH_SEC / EDGE_BUSY_MIN = 115 lần là hết giờ trước
SENT_KEEP = 3600                   # nhớ giờ các lần gửi trong 1 giờ gần nhất
WATCH_RETRY = 240                  # đọc lỗi / chưa chi đủ: lượt lịch kế (5 phút) xem lại
STALE_SLOT_SEC = 6 * 3600          # khung đã quá giờ lâu hơn chừng này thì bỏ qua (dùng khung mới hơn)
# Cloudflare trước faucet chặn theo IP (429 trang HTML, "error code: 1015") khi gửi dày: KHÔNG phải faucet từ chối
# (yêu cầu chưa tới faucet) -> giữ nguyên nonce, nghỉ chừng này rồi thử lại. Testnet 01/12 08:38Z: faucet trả 503
# "Faucet busy; retry with the same nonce" + Retry-After 1, nhưng thử lại sau ~1 giây thì lần thứ 4 đã bị Cloudflare
# 429 -> nghỉ EDGE_LIMIT_WAIT hoặc đúng giờ Cloudflare hẹn (từ 23/12 chờ đúng số giây faucet hẹn).
EDGE_LIMIT_WAIT = 900
# Giờ hẹn sau khi bị Cloudflare chặn tính từ LÚC BỊ CHẶN (đầu lượt + các lần nghỉ đã ngủ) cộng biên này. 02/12: chặn lúc
# 10:44:55Z (Retry-After 1 giờ) nhưng hẹn tính từ đầu lượt 10:44:30 -> 11:44:31 gửi sớm 24 giây, lại bị 429.
EDGE_MARGIN_SEC = 60
# Faucet bận: GIỮ nonce, đợt tối đa 15 lần cách nhau 20 giây, mỗi 20 phút một đợt (chủ ví chọn 25/12; testnet 07/12 bận ~3,5 giờ rồi
# nhận được bằng CÙNG nonce). Hướng dẫn chính thức (llms.txt 08/12) nói faucet_busy có thể "record its nonce as
# failed" -> nếu gửi lại nonce đó bị từ chối hẳn (4xx không kèm giờ chờ) thì KHÔNG nghỉ 6 giờ: nghỉ BUSY_WAIT rồi
# dùng khung kế tiếp (nonce cao hơn). "`transfer_failed` is final and unpaid: sign a higher nonce" -> 1 phút (30/12, trước 1 giờ).
# `agent_spend_missing` (lần nhận trước chưa chi cho miner): agent thường chi ngay sau khi nhận -> 30 phút;
# hiếm gặp vì đã kiểm chi trên explorer trước khi xin (paid_since).
REFUSE_WAIT_BY_REASON = {"transfer_failed": 60, "transfer_preparation_failed": 60, "agent_spend_missing": 1800}
# LÀN BẤT ĐỒNG BỘ (llms.txt "Get Testnet FLOP", 10/12): /chain báo `asyncClaims: true` -> gửi kèm "async": true. Faucet
# trả 202 {status: "pending", receipt, Retry-After} = đã giữ chỗ trong sổ; chờ Retry-After rồi hỏi
# GET <claimPath>/status với "Authorization: Bearer <receipt>" tới khi 200 (included / finalized) hoặc 502
# (transfer_failed). Biên nhận chỉ nằm trong file trạng thái trên máy, KHÔNG in ra log, KHÔNG đưa vào URL.
POLL_MIN_SEC = 10                  # nhịp hỏi trạng thái tối thiểu (Retry-After nhỏ hơn thì vẫn chờ chừng này)
POLL_MAX_SEC = 60                  # Retry-After lớn hơn thì lượt này dừng, lượt lịch sau (5 phút) hỏi tiếp
POLL_TRIES = 8                     # tối đa số lần hỏi trong một lượt (~1–8 phút), còn chờ thì lượt sau hỏi tiếp
# 502 KHÔNG kèm lý do khi hỏi biên nhận: Cloudflare thay nội dung 502 của faucet bằng trang lỗi của nó, nên mất chữ "transfer_failed".
# Kiểm 25/12: cùng một giây, biên nhận lạ -> 404 của faucet, biên nhận của mình -> 502; llms.txt: ở đường này 502 = transfer_failed,
# "final and unpaid: sign a higher nonce". Giữ chữ ký cũ là mất lượt: 24-25/12 gửi lại nó được nhận 5 lần, hỏng cả 5, trong khi chữ ký
# mới của cùng ví (20:16Z, 23:31Z) có tiền sau ~1 phút. Nên: 502 thì chờ chừng này hỏi lại ngay trong lượt
# (đúng Retry-After 60 giây kèm trang 502); vẫn 502 thì bỏ chữ ký cũ, xin tiếp ngay bằng chữ ký mới hơn (trước đó mất ~8 phút mỗi lần hỏng;
# chữ ký mới cũng hỏng khi faucet trả chậm: 25/12 07:36Z); chưa có cái mới thì như trước (sau UNCLEAR_MAX gửi lại cùng nonce).
RENEW_AFTER = 60
RENEWED = "502:unclear-new-signature"
POLL_ERROR_WAIT = 300              # hỏi trạng thái lỗi mạng / 5xx khác: giữ biên nhận, thử lại sau chừng này
DONE_STATES = ("included", "finalized")
# Nạp lại không còn chờ 24 giờ (xem docstring). Sau khi nhận: hẹn REFILL_RETRY rồi kiểm chi; chi chưa đủ -> SPEND_WAIT.
REFILL_RETRY = fac.REFILL_RETRY
SPEND_WAIT = 900
REFILL_MIN_SPEND = fac.REFILL_MIN_SPEND
# Chạy xong hết phiên mới xin: luật chung của hai làn nằm ở flop_agent_claim.spend_hold.
SPEND_HOLD, spend_hold = fac.SPEND_HOLD, fac.spend_hold
READ_TRIES = 3                      # explorer hay lỗi 503 một lần rồi đọc lại được ngay
RPC_URLS = ("https://flop-testnet-rpc.publicnode.com", "https://testnet.flop.network/")


PAID = object()                     # renew_mid_burst: tiền của đơn bị giữ đã về ví
RESEND = "resend-same-claim"        # follow_receipt(keep=True): chưa có kết quả cuối, giữ biên nhận và gửi lại ĐÚNG đơn cũ
RECEIPT_EVERY = 60                 # đang giữ đơn: hỏi biên nhận + xem ví mỗi phút, xen giữa các lần gửi lại


def http_get_receipt(url: str, receipt: str):
    """GET trạng thái làn async với biên nhận ở header (không ở URL). -> (status, JSON | None, headers)."""
    r = requests.get(url, headers={"User-Agent": UA, "Authorization": f"Bearer {receipt}"}, timeout=30)
    try:
        data = r.json() if r.content else None
    except ValueError:
        data = None
    return r.status_code, data, dict(r.headers)


def http_post_sync(url, body):
    """POST của làn đồng bộ: faucet giữ kết nối tới khi trả tiền xong nên chờ lâu hơn hẳn làn async."""
    r = requests.post(url, json=body, headers={"User-Agent": UA}, timeout=fac.SYNC_POST_TIMEOUT)
    try:
        data = r.json() if r.content else None
    except ValueError:
        data = None
    return r.status_code, data, dict(r.headers)


def home_sync() -> bool:
    """Máy nhà gửi đồng bộ? Mặc định CÓ (xem HOME_WINDOW); FLOP_FAUCET_SYNC=off trên máy = async."""
    return os.environ.get("FLOP_FAUCET_SYNC", "").strip().lower() not in ("0", "false", "off", "no")


def home_keep() -> bool:
    """Giữ đơn qua 502 (fac.HOLD_502_SEC): mặc định CÓ khi gửi async (xem HOME_WINDOW); FLOP_FAUCET_KEEP_CLAIM=on / off trên máy để ép."""
    return fac.keep_claim() if os.environ.get("FLOP_FAUCET_KEEP_CLAIM", "").strip() else not home_sync()


def _forget(state: dict) -> None:
    for k in ("pending", "busy_nonce", "receipt", "unclear_ts", "bare502"):
        state.pop(k, None)


def _granted(state: dict, nonce: str, now: float, tx: str) -> None:
    state.setdefault("used", []).append(nonce)
    _forget(state)
    state["last_ok_ts"] = int(now)
    state["next_ts"] = int(now) + REFILL_RETRY
    state["last_tx"] = str(tx or "")[:80]


def follow_receipt(state: dict, now: float, url: str, *, get_receipt=http_get_receipt, sleep=time.sleep,
                   first_wait=None, log=print, slept: int = 0, newer=None, keep: bool = False):
    """Hỏi trạng thái biên nhận async đang giữ. -> kết quả ngắn, hoặc None nếu biên nhận không còn dùng được
    (401/404: bỏ biên nhận, gửi lại CÙNG nonce — faucet hứa cùng nonce không trả hai lần).
    `keep`: 502 / 5xx / mất mạng chưa phải kết quả cuối -> RESEND; chỉ bỏ đơn khi fac.bare_502 nói đã quá lâu (-> None, RENEWED)."""
    receipt, nonce = state.get("receipt"), state.get("pending")
    wait = first_wait
    for i in range(POLL_TRIES):
        if wait:
            w = max(POLL_MIN_SEC, int(wait))
            if w > POLL_MAX_SEC:
                state["next_ts"] = now + slept + w
                return "async-pending"
            sleep(w)
            slept += w
        try:
            st, body, hdr = get_receipt(url, receipt)
        except Exception as e:
            if keep:
                return RESEND
            state["next_ts"] = now + slept + POLL_ERROR_WAIT
            return f"async-poll-error:{type(e).__name__}"
        note = fac.answer_note(body, receipt)
        body = body if isinstance(body, dict) else {}
        status = str(body.get("status") or body.get("reason") or "")[:40]
        if st == 200 and status in DONE_STATES:
            _granted(state, nonce, now + slept, body.get("txHash"))
            return f"claimed-async:{status}:{state['last_tx'][:18]}"
        failed = fac.failure_reason(body)
        if failed:
            state.setdefault("used", []).append(nonce)
            _forget(state)
            state["next_ts"] = now + slept + REFUSE_WAIT_BY_REASON[failed]
            state["last_refusal"] = f"{st}:{failed}"
            log(f"faucet báo chuyển tiền hỏng ({st}): {note}")
            return f"refused:{st}:{failed}"
        if st in (401, 403, 404, 410):
            state.pop("receipt", None)
            state.pop("unclear_ts", None)
            state.pop("bare502", None)
            log(f"biên nhận async không còn dùng được ({st}) — gửi lại cùng nonce")
            return None
        if st == 202 or (st == 200 and status == "pending"):
            state.pop("unclear_ts", None)
            state.pop("bare502", None)
            wait = fac._wait_s(hdr, body) or POLL_MIN_SEC
            log(f"[{i + 1}/{POLL_TRIES}] faucet đang xử lý (async {status or st}) — chờ {max(POLL_MIN_SEC, wait)}s")
            continue
        if keep:
            if st == 502 and fac.bare_502(state, now + slept):
                first, reads = state["bare502"]
                state.setdefault("used", []).append(nonce)
                _forget(state)
                state["last_refusal"] = RENEWED
                log(f"biên nhận 502 suốt {int(now + slept - first) // 60} phút ({reads} lần) — bỏ đơn cũ, dùng chữ ký mới hơn")
                return None
            if st == 429:
                state["hold_until"] = now + slept + max(EDGE_LIMIT_WAIT, fac._wait_s(hdr, body) or 0)
            log(f"hỏi biên nhận chưa rõ ({st}: {note}) — giữ biên nhận, gửi lại đúng đơn cũ")
            return RESEND
        first = state.get("unclear_ts")
        if st == 502 and newer is not None and newer():
            if not isinstance(first, (int, float)) or not RENEW_AFTER <= now + slept - first:
                fac.receipt_unclear(state, now + slept)             # nhớ lần 502 đầu (kể cả khi lượt bị ngắt giữa chừng)
                log(f"hỏi biên nhận gặp 502 ({note}) — chờ {RENEW_AFTER}s hỏi lại")
                wait = RENEW_AFTER
                continue
            state.setdefault("used", []).append(nonce)
            for k in ("pending", "receipt", "busy_nonce", "unclear_ts"):
                state.pop(k, None)
            state["last_refusal"] = RENEWED
            log(f"biên nhận vẫn 502 sau {int(now + slept - first)}s ({note}) — coi là chuyển tiền hỏng, dùng chữ ký mới hơn")
            return None
        if fac.receipt_unclear(state, now + slept):                # hỏi mãi không rõ: gửi lại CÙNG nonce
            state.pop("receipt", None)
            state.pop("unclear_ts", None)
            log(f"biên nhận vẫn chưa rõ sau {fac.UNCLEAR_MAX // 60} phút ({st}: {note}) — gửi lại cùng nonce")
            return None
        state["next_ts"] = now + slept + POLL_ERROR_WAIT          # 5xx khác / 429: giữ biên nhận, lượt sau hỏi lại
        log(f"hỏi biên nhận chưa rõ ({st}: {note}) — giữ biên nhận, lượt sau hỏi lại")
        return f"async-poll-retry:{st}"
    state["next_ts"] = now + slept + POLL_MIN_SEC * 6
    return "async-pending"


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


def paid_since(address: str, since_ts: float):
    """minerPaid (FLOP) của các kênh PAID của ví settle SAU `since_ts`, đọc explorer. None = không đọc được."""
    for i in range(3):
        try:
            r = requests.get(f"{EXPLORER}/api/compute-channels", params={"agent": address, "limit": "50"},
                             headers={"User-Agent": UA}, timeout=20)
            if r.status_code < 500:
                r.raise_for_status()
                d = r.json()
                rows = d.get("data") if isinstance(d, dict) else d
                if not isinstance(rows, list):
                    return None
                return fac.paid_total(rows, since_ts)
        except (requests.RequestException, ValueError):
            pass
        time.sleep(2 * (i + 1))
    return None


def free_balance(address: str):
    """Số dư dùng được (FLOP) đọc thẳng chain; None = không đọc được."""
    pk = flop_gateway.account_pubkey(address)
    if pk is None:
        return None
    key = ("0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"
           + hashlib.blake2b(pk, digest_size=16).hexdigest() + pk.hex())
    for url in RPC_URLS:
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "state_getStorage", "params": [key]},
                              headers={"User-Agent": UA}, timeout=15)
            b = bytes.fromhex(str(r.json().get("result") or "")[2:])
        except (requests.RequestException, ValueError, AttributeError):
            continue
        if len(b) >= 64:
            return max(0, int.from_bytes(b[16:32], "little") - int.from_bytes(b[48:64], "little")) / 1e18
    return None


def agent_repo():
    """"chủ/repo" GitHub của bản mã này (đọc origin của git); None = không biết."""
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "config", "--get", "remote.origin.url"],
                             capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", out.strip())
    return m.group(1) if m else None


def agent_alive():
    """Hàm `alive` cho fac.running_sessions: còn lượt Actions chưa xong nào tạo TRƯỚC lúc mở phiên không (đọc công khai, không cần khoá).
    Không đọc được, hoặc danh sách không lùi tới lúc mở phiên -> coi như phiên còn chạy."""
    repo, runs = agent_repo(), None
    try:
        if repo:
            r = requests.get(f"https://api.github.com/repos/{repo}/actions/workflows/agent_cron.yml/runs", params={"per_page": "60"},
                             headers={"User-Agent": UA}, timeout=20)
            r.raise_for_status()
            runs = [(datetime.fromisoformat(x["created_at"].replace("Z", "+00:00")).timestamp(), x["status"]) for x in r.json()["workflow_runs"]]
    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
        runs = None

    def alive(opened):
        before = [status for at, status in runs or [] if at <= opened]
        return not before or any(status != "completed" for status in before)
    return alive


def open_sessions(address: str, now: float):
    """Số phiên của ví mở trong SPEND_HOLD giây qua mà chưa chốt; None = không đọc được."""
    for i in range(READ_TRIES):
        if i:
            time.sleep(2 * i)
        try:
            r = requests.get(f"{EXPLORER}/api/compute-channels", params={"agent": address, "limit": "50"}, headers={"User-Agent": UA},
                             timeout=20)
            r.raise_for_status()
            d = r.json()
            rows = d.get("data") if isinstance(d, dict) else d
            return fac.running_sessions(rows, now, agent_alive()) if fac.running_sessions(rows, now) else 0
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            continue
    return None


def wallet_state(address: str, now: float) -> tuple:
    return free_balance(address), open_sessions(address, now)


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


LEAD_SEC = 240      # đợt máy nhà mở ở phút 1, khung chữ ký ở phút 4: lấy luôn khung sắp tới, để nonce cao hơn làn Actions


def pick(doc: dict, state: dict, now: float, lead: float = 0, shared: bool = False):
    """Chữ ký sẽ gửi: nonce đang dở nếu có; không thì khung đã tới giờ (không quá STALE_SLOT_SEC) mới nhất chưa dùng.
    `shared`: ưu tiên số thứ tự dùng chung với làn Actions (fac.shared_nonce)."""
    claims = [c for c in doc.get("claims") or [] if isinstance(c, dict)]
    pend = state.get("pending")
    if pend:
        for c in claims:
            if c.get("nonce") == pend:
                return c
    used = set(state.get("used") or [])
    floor = max(_max_nonce(used), _nonce_int(state.get("nonce_floor")))   # faucet: nonce mới phải CAO HƠN mốc
    due = [c for c in claims if c.get("nonce") not in used and _nonce_int(c.get("nonce")) > floor
           and now - max(STALE_SLOT_SEC, fac.SHARED_BLOCK if shared else 0) <= int(c.get("not_before") or 0) <= now + lead]
    want = fac.shared_nonce(now, state.get("last_ok_ts"), floor) if shared else None
    for c in due if want else ():
        if str(c["nonce"]) == want:
            return c
    return max(due, key=lambda c: int(c["not_before"])) if due else None


def _next_slot(doc: dict, state: dict, now: float):
    """not_before của chữ ký SẮP tới có nonce cao hơn mốc (chưa dùng) — None nếu hết."""
    used = set(state.get("used") or [])
    floor = max(_max_nonce(used), _nonce_int(state.get("nonce_floor")))
    nb = [int(c.get("not_before") or 0) for c in doc.get("claims") or [] if isinstance(c, dict)
          and c.get("nonce") not in used and _nonce_int(c.get("nonce")) > floor and int(c.get("not_before") or 0) > now]
    return min(nb) if nb else None


def run(doc: dict, state: dict, now: float, *, get=http_get, post=http_post, txs_fn=wallet_txs, sleep=time.sleep,
        log=print, get_receipt=http_get_receipt, spend_fn=paid_since, window=None, clock=None, watch=False, save=None,
        sync=False, keep=False, wallet_fn=None) -> str:
    """Một lượt; sửa `state` tại chỗ; trả kết quả ngắn. `window` (fac.claim_window) = chỉ GỬI yêu cầu xin trong khung;
    `clock()` = giờ thật trong đợt (mặc định now + giây đã ngủ). `watch` = canh gần trọn 20 phút (WATCH_SEC), bỏ qua `window`;
    `keep` = giữ đơn đã được nhận qua 502 (xem follow_receipt).
    `save()` = ghi trạng thái ngay (trước khi gửi, sau khi có biên nhận) để lượt bị ngắt không gửi dồn hay mất biên nhận."""
    if watch:
        window = None
    save = save or (lambda: None)
    addr, gen = doc.get("address") or "", str(doc.get("genesis") or "").lower()

    def choose(st, at, ld=0):
        return pick(doc, st, at, ld, shared=keep)

    if now < int(state.get("next_ts") or 0):
        return "wait"
    txs = txs_fn(addr)
    last = int(state.get("last_ok_ts") or 0)
    if txs is not None:
        recent = [g for g in fac.incoming_grants(txs, addr) if now - g["ts"] < fac.DAY and fac.MIN_GRANT <= g["amount"] <= fac.MAX_AMOUNT]
        if recent:
            got = max(g["ts"] for g in recent)
            if got > last:                                 # khoản mới (kể cả làn agent nhận): lần xin dở không còn nghĩa
                _forget(state)
            last = max(last, got)
            state["last_ok_ts"] = last
    lead = LEAD_SEC if window is not None else 0
    if keep and state.get("pending") and txs is not None and not (state.get("receipt") and state.get("bare502")) and 0 < _nonce_int(state["pending"]) // 1000 < now - fac.KEEP_NONCE_AGE:
        state.setdefault("used", []).append(state["pending"])      # giữ quá lâu (faucet cứ nói "đang chờ" / bận) mà ví vẫn chưa có tiền: thôi
        _forget(state)
    s502 = state.get("sync_502")
    if (state.get("pending") and not state.get("receipt") and fac.renew_due(s502, state["pending"], now, txs is not None)
            and pick(doc, {**state, "pending": None, "used": [*(state.get("used") or []), s502[0]]}, now, lead) is not None):
        state.setdefault("used", []).append(s502[0])          # đủ lâu mà ví chưa có tiền / không đọc được: dùng cái mới hơn
        for k in ("pending", "busy_nonce", "sync_502"):
            state.pop(k, None)
        log(f"đơn đồng bộ gặp 502 / hết giờ chờ, {'ví chưa có tiền' if txs is not None else 'không đọc được ví'} — dùng chữ ký mới hơn")
    # Nonce dở mới chỉ bị báo đầy ở cổng (chưa tới faucet): đổi sang chữ ký mới nhất. Giữ mãi thì làn kia lọt cửa với nonce
    # cao hơn là nó thành vô dụng: 26/12 giữ nonce 14:24 tới 16:29, lần duy nhất lọt cửa nhận 409 nonce_reused.
    old = state.get("pending")
    if not keep and old and old == state.get("busy_nonce") and old != state.get("maybe_in") and not state.get("receipt") \
            and pick(doc, {**state, "pending": None, "used": [*(state.get("used") or []), old]}, now, lead) is not None:
        state.setdefault("used", []).append(old)
        for k in ("pending", "busy_nonce"):
            state.pop(k, None)
    if keep and old and old != state.get("maybe_in") and not state.get("receipt"):
        state.pop("pending", None)                         # chưa lần nào tới faucet: tính lại số chung với làn Actions
    if last and now - last < fac.DAY and not state.get("pending"):
        spent = spend_fn(addr, last)
        if spent is not None and spent < REFILL_MIN_SPEND:
            state["next_ts"] = now + (WATCH_RETRY if watch else SPEND_WAIT)
            return f"wait-spend:{spent:.3f}"               # chưa chi đủ từ lần nhận trước: chưa xin
    if wallet_fn is not None and not state.get("receipt"):    # đơn đã được nhận thì theo tới cùng
        free, running = wallet_fn(addr, now)
        left = spend_hold(state, now, free, running)
        if left:
            state["next_ts"] = now + min(left, WATCH_RETRY)    # lượt lịch kế (5 phút) xem lại, để phiên xong là xin ngay
            return fac.hold_note(free, running, left)
    base = fac.base_url()
    try:
        cs, chain = get(f"{base}/chain")
        ls, lim = get(f"{base}/limits")
    except Exception as e:
        state["next_ts"] = now + (WATCH_RETRY if watch else TRANSIENT_WAIT)
        return f"error-read:{type(e).__name__}"
    chain = chain if isinstance(chain, dict) else {}
    if cs != 200 or ls != 200 or not chain.get("network") or not chain.get("genesisHash") or not isinstance(lim, dict):
        state["next_ts"] = now + (WATCH_RETRY if watch else TRANSIENT_WAIT)
        return f"error-read:http {cs}/{ls}"               # faucet lỗi tạm (25/12: từng nghỉ 1 giờ vì tưởng sai mạng)
    if str(chain.get("network")) != "testnet" or str(chain.get("genesisHash") or "").lower() != gen \
            or gen != fac.expected_genesis():
        state["next_ts"] = now + 3600
        return "chain-mismatch"                       # chữ ký chỉ hợp lệ cho đúng genesis đã ký
    fau = (lim or {}).get("faucet") if isinstance(lim, dict) else None
    fau = fau if isinstance(fau, dict) else {}
    path = ((fau.get("agent") or {}) if isinstance(fau.get("agent"), dict) else {}).get("claimPath")
    if ls != 200 or fau.get("status") != "open" or not isinstance(path, str) or not path.startswith("/"):
        state["next_ts"] = now + CLOSED_WAIT
        return f"faucet-closed:{fau.get('status')}"

    def has_newer(at):
        return pick(doc, {**state, "pending": None, "used": [*(state.get("used") or []), state["pending"]]}, at) is not None

    def late_grant():
        """502 mà tiền vẫn về ví: ghi nhận, KHÔNG xin thêm."""
        got = max((g["ts"] for g in fac.incoming_grants(txs_fn(addr) or [], addr)
                   if fac.MIN_GRANT <= g["amount"] <= fac.MAX_AMOUNT), default=0)
        if got <= int(state.get("last_ok_ts") or 0) or now - got >= fac.DAY:
            return False
        state["last_ok_ts"], state["next_ts"] = got, int(now) + REFILL_RETRY
        return True

    use_async = chain.get("asyncClaims") is True and not sync
    status_url = f"{base}{path.rstrip('/')}/status"
    if state.get("receipt") and state.get("pending"):
        out = follow_receipt(state, now, status_url, get_receipt=get_receipt, sleep=sleep, log=log,
                             newer=None if keep else lambda: has_newer(now), keep=keep)
        if out is not None and out != RESEND:
            return out
        if state.get("last_refusal") == RENEWED and late_grant():
            return "claimed-late"
    c = choose(state, now, lead)
    if c is None:
        left = sum(1 for x in doc.get("claims") or [] if int(x.get("not_before") or 0) > now)
        nxt = _next_slot(doc, state, now)
        state["next_ts"] = nxt if nxt is not None else now + CLOSED_WAIT
        return "no-signature" if left else "no-signature:file-exhausted"
    if window is not None and not fac.in_window(now, window):
        state["next_ts"] = max(now + 60, fac.next_window_start(now, window))
        return "window-wait"                              # ngoài khung máy nhà (làn Actions đang xin)
    resumed = state.get("pending") == c["nonce"]
    state["pending"] = c["nonce"]
    queued = False
    last_wait = 0                                       # số giây faucet hẹn ở lần bận cuối
    slept = 0                                           # giây đã ngủ trong lượt (giờ thật = now + slept)

    def t_now():
        return clock() if clock is not None else now + slept

    def nap(sec):
        nonlocal slept
        sleep(sec)
        slept += sec

    def recent_sends():
        return [x for x in state.get("sent") or [] if isinstance(x, (int, float)) and t_now() - SENT_KEEP < x <= t_now()]

    def hold():
        """Còn bao nhiêu giây mới được gửi: giờ faucet hẹn ở lần gửi trước (kể cả lượt trước)."""
        until = float(state.get("hold_until") or 0)
        if until - t_now() > fac.WAIT_MAX:                  # đồng hồ máy từng chạy sai
            until = 0
        return max(0, int(until - t_now() + 0.999))

    def can_wait(sec):
        if watch:
            return t_now() + sec - now < WATCH_SEC
        return fac.in_window(t_now() + sec, window) if window is not None else slept + sec < BUSY_WAIT

    shut = ""
    poll_at = t_now() + RECEIPT_EVERY                    # đang giữ đơn: lần hỏi biên nhận kế tiếp
    held = False                                        # faucet từng giữ kết nối tới hết giờ chờ: tiền có thể đang về
    recheck = 0                                         # lần xem ví kế tiếp để thay đơn bị giữ (renew_mid_burst)

    def renew_mid_burst():
        """30/12 (chủ ví): đơn đồng bộ bị giữ tới hết giờ chờ mà không ra tiền -> thay NGAY trong đợt bằng chữ ký mới hơn
        (fac.renew_due: 5 phút khi ví đọc được mà chưa có tiền, 10 phút khi không đọc được). Chưa có chữ ký mới hơn: giữ."""
        nonlocal recheck
        s502 = state.get("sync_502")
        if not (sync and not state.get("receipt") and isinstance(s502, list) and len(s502) == 2
                and s502[0] == c["nonce"] and t_now() >= max(recheck, s502[1] + RENEW_AFTER)):
            return None
        recheck = t_now() + RENEW_AFTER
        if late_grant():
            return PAID
        if not fac.renew_due(s502, c["nonce"], t_now(), txs_fn(addr) is not None):
            return None
        newer = pick(doc, {**state, "pending": None, "used": [*(state.get("used") or []), c["nonce"]]}, t_now())
        if newer is None:
            return None
        state.setdefault("used", []).append(c["nonce"])
        for k in ("busy_nonce", "sync_502", "maybe_in"):
            state.pop(k, None)
        state["pending"] = newer["nonce"]
        save()
        log(f"đơn bị giữ quá {fac.TIMEOUT_RENEW // 60} phút mà chưa có tiền — dùng chữ ký mới hơn")
        return newer

    tries = WATCH_TRIES if watch else TRIES
    for i in range(tries):
        if held and late_grant():
            state.setdefault("used", []).append(c["nonce"])
            _forget(state)
            log("tiền đã về ví sau lần faucet giữ kết nối — dừng, không gửi nữa")
            return "claimed-late"
        fresh = renew_mid_burst()
        if fresh is PAID:
            state.setdefault("used", []).append(c["nonce"])
            _forget(state)
            log("tiền của đơn bị giữ đã về ví — dừng, không gửi nữa")
            return "claimed-late"
        if fresh is not None:
            c, resumed, queued = fresh, False, False
        if keep and state.get("receipt") and t_now() >= poll_at:
            if late_grant():
                state.setdefault("used", []).append(c["nonce"])
                _forget(state)
                log("tiền của đơn đang giữ đã về ví — dừng, không gửi nữa")
                return "claimed-late"
            out = follow_receipt(state, t_now(), status_url, get_receipt=get_receipt, sleep=nap, log=log, keep=True)
            poll_at = t_now() + RECEIPT_EVERY
            save()
            if out is not None and out != RESEND:
                return out
            if out is None and not state.get("pending"):       # faucet bỏ đơn này: chữ ký mới hơn
                c = choose(state, t_now())
                if c is None:
                    state["next_ts"] = int(t_now()) + POLL_MIN_SEC * 6
                    return "claim-dropped-by-faucet"
                state["pending"], resumed, queued = c["nonce"], False, False
        h = hold() if watch else 0
        if h:
            if not can_wait(h):
                if i == 0 and not resumed:
                    state.pop("pending", None)            # chữ ký này chưa gửi lần nào
                break
            nap(h)
        shut = fac.wait_open(lambda: get(f"{base}/limits"), nap, can_wait, log, WATCH_POLL_SEC)
        if shut:                                          # đóng tới hết khung: không gửi, đợt kế canh tiếp
            log(f"faucet vẫn đóng ({shut}) — hết đợt, đã gửi {i} lần")
            if i == 0 and not resumed:
                state.pop("pending", None)                # chữ ký này chưa gửi lần nào
            break
        try:
            req = {"address": addr, "nonce": c["nonce"], "signature": c["signature"]}
            if use_async:
                req["async"] = True
            if watch:
                state["sent"] = [*recent_sends(), t_now()]
                state["hold_until"] = t_now() + WATCH_MIN
                save()
            st, body, hdr = post(f"{base}{path}", req)
        except Exception as e:
            st, body, hdr = 0, {"reason": type(e).__name__}, {}
            if sync:                                      # có thể đã tới faucet: xem ví rồi đợt sau mới đổi chữ ký
                state["sync_502"] = [c["nonce"], int(t_now()) + fac.TIMEOUT_RENEW - RENEW_AFTER]
        edge = not isinstance(body, dict)               # không phải JSON của faucet (trang lỗi của Cloudflare)
        body = body if isinstance(body, dict) else {}
        reason = str(body.get("reason") or "")[:60]
        detail = reason or str(body.get("error") or "")[:60]   # faucet 01/12 trả {"error": "Faucet busy; ..."}
        wait = fac._wait_s(hdr, body)
        if not (reason == "faucet_busy" and str(body.get("queue") or "") == "busy"):
            state["maybe_in"] = c["nonce"]                      # có thể đã tới faucet: giữ nonce này qua các đợt
        if st == 200 and body.get("success") is True:
            _granted(state, c["nonce"], now, body.get("txHash"))
            return f"claimed:{state['last_tx'][:18]}"
        held = held or (sync and st == 0 and reason == "ReadTimeout")
        if sync and st == 502 and reason not in fac.FINAL_FAILURES:
            state["sync_502"] = [c["nonce"], int(t_now())]      # chưa rõ: lượt sau xem ví rồi mới đổi chữ ký
            state["next_ts"] = int(t_now()) + RENEW_AFTER
            return "sync-502"
        if st == 202 and isinstance(body.get("receipt"), str) and body["receipt"]:
            # Làn async: faucet đã giữ chỗ cho nonce này -> giữ biên nhận (trong file trạng thái), hỏi trạng thái.
            state["receipt"] = body["receipt"]
            state.pop("unclear_ts", None)
            state.pop("bare502", None)
            save()
            log(f"faucet nhận yêu cầu async (202 {str(body.get('status') or '')[:20]}) — chờ kết quả")
            out = follow_receipt(state, now, status_url, get_receipt=get_receipt, sleep=sleep, log=log,
                                 first_wait=wait or POLL_MIN_SEC, slept=slept,
                                 newer=(lambda: has_newer(t_now())) if watch and not keep else None, keep=keep)
            if out == RESEND:
                poll_at = t_now() + RECEIPT_EVERY
                nap(WATCH_MIN)
                continue
            if out is not None:
                return out
            if watch and state.get("last_refusal") == RENEWED:
                if late_grant():
                    return "claimed-late"
                c = choose(state, t_now())
                if c is not None:                           # xin tiếp ngay trong lượt; hold_until / WATCH_SEC vẫn giữ nhịp
                    state["pending"], resumed, queued = c["nonce"], False, False
                    continue
            state["next_ts"] = now + slept + POLL_MIN_SEC * 6    # biên nhận hỏng ngay: lượt sau gửi lại cùng nonce
            return "async-receipt-lost"
        if st == 202:
            # 202 mà không có biên nhận: faucet đã nhận nhưng không cho cách hỏi -> giữ nonce, lượt sau gửi lại CÙNG nonce.
            state["next_ts"] = now + slept + POLL_ERROR_WAIT
            return "async-accepted-no-receipt"
        queued = queued or reason == "grant_pending"
        swap = ""
        if reason == "faucet_busy" and str(body.get("queue") or "") == "busy":
            detail += " edge"                                   # đầy ở cổng, chưa tới faucet: chữ ký còn nguyên
        if reason == "faucet_busy":
            state["busy_nonce"] = c["nonce"]                    # nhớ: nonce này từng bị bận (có thể bị ghi hỏng)
            if not detail.endswith(" edge") and not queued and not (keep and state.get("receipt")):
                # llms.txt + SDK 0.18: faucet_busy KHÔNG kèm queue "busy" = tới faucet rồi bị từ chối, không trả gì, nonce có
                # thể đã ghi hỏng -> lần sau dùng chữ ký mới hơn. Chưa có cái mới: giữ, 409 đã có đường xử lý riêng.
                newer = pick(doc, {**state, "pending": None, "used": [*(state.get("used") or []), c["nonce"]]}, t_now())
                if newer is not None:
                    state.setdefault("used", []).append(c["nonce"])
                    state.pop("busy_nonce", None)
                    c, state["pending"], swap = newer, newer["nonce"], "đổi sang chữ ký mới hơn"
        if st == 429 and edge:
            # Cloudflare chặn tần suất theo IP: yêu cầu chưa tới faucet -> giữ nonce đang dở, nghỉ rồi thử lại.
            # Nếu faucet thật ra đã cấp (grant_pending trước đó), lượt sau thấy khoản nhận trên explorer.
            state["next_ts"] = now + slept + max(EDGE_LIMIT_WAIT, wait or 0) + EDGE_MARGIN_SEC
            state["last_refusal"] = "429:edge-rate-limit"
            if watch:
                log(f"bị chặn vì gửi dày: {len(recent_sends())} lần trong 1 giờ gần nhất — nghỉ {int(state['next_ts'] - t_now())}s")
            return "edge-rate-limited:429"
        if reason not in fac.FINAL_FAILURES and (st >= 500 or st == 0 or reason in ("retry_later", "indexer_unavailable", "grant_pending", "faucet_busy")):
            pause, why = fac.busy_pause(wait)             # đúng giờ faucet hẹn, ít nhất 20 giây
            if watch and detail.endswith(" edge"):        # đầy ở cổng: đúng số giây faucet hẹn, ít nhất 10
                pause = max(EDGE_BUSY_MIN, int(wait)) if wait else WATCH_MIN
            elif watch and wait is not None:
                pause = max(wait, WATCH_MIN)
            elif watch:
                pause = max(pause, WATCH_MIN)               # không hẹn: vẫn cách nhau WATCH_MIN
            log(f"[{i + 1}{'' if watch else f'/{tries}'}] faucet bận ({st} {detail}) — chờ {pause}s ({why}), {swap or 'giữ nguyên nonce'}")
            last_wait = wait or 0
            if watch:
                state["hold_until"] = t_now() + pause       # vòng sau chờ đủ rồi mới xem faucet còn mở không
                continue
            if i < tries - 1:
                if window is not None and not fac.in_window(t_now() + pause, window):
                    break                                 # khung sắp hết: dừng đợt, nhường làn Actions
                if window is None and slept + pause >= BUSY_WAIT:
                    break                                 # hẹn quá dài: để đợt kế
                nap(pause)
            continue
        if st == 409 and reason == "nonce_reused" and not queued:
            # Làn Actions đã dùng nonce cao hơn (cùng tài khoản): KHÔNG phải bị từ chối. Bỏ nonce này, nhớ mốc faucet báo,
            # dùng chữ ký ký sẵn kế tiếp có nonce cao hơn: có cái tới giờ -> lượt sau (5 phút); chưa -> đúng giờ của nó.
            # Trước 13/12 rơi vào nhánh dưới = chờ 6 giờ (hoặc 25 phút nếu nonce từng bận).
            state.setdefault("used", []).append(c["nonce"])
            _forget(state)
            fl = fac.nonce_floor(body)
            if fl:
                state["nonce_floor"] = str(max(fl, _nonce_int(state.get("nonce_floor"))))
            theirs = next((x for x in doc.get("claims") or [] if isinstance(x, dict) and str(x.get("nonce")) == str(fl)), None)
            if keep and theirs is not None and str(fl) not in state["used"] and fac.shared_adopt(c["nonce"], fl, t_now()):
                state["pending"] = state["maybe_in"] = theirs["nonce"]   # faucet đã nhận số này
                log("làn GitHub đã gửi đơn mới hơn — dùng chung số thứ tự của đơn đó")
                if watch:
                    c, resumed = theirs, True
                    continue                                    # hold_until giữ nhịp
                state["next_ts"] = int(t_now()) + 60
                return "nonce-reused-shared-claim"
            state["last_refusal"] = "409:nonce_reused"
            nxt = None if pick(doc, state, now + slept) is not None else _next_slot(doc, state, now + slept)
            state["next_ts"] = nxt if nxt is not None else now + slept + 60
            return "nonce-reused-next-signature"
        # Kết quả cuối (4xx): nonce này xong; hẹn đúng giờ faucet báo, không có thì 1 giờ (429) hoặc 6 giờ.
        if keep and state.get("receipt"):
            if st == 429:                                       # đơn đang giữ còn nguyên, chỉ nghỉ
                state["next_ts"] = int(t_now()) + max(EDGE_LIMIT_WAIT, wait or 0)
                return "rate-limited-keep-claim:429"
            if reason == "agent_spend_missing" and late_grant():     # đơn đang giữ vừa được trả
                state.setdefault("used", []).append(c["nonce"])
                _forget(state)
                return "claimed-late"
            for k in ("receipt", "bare502", "unclear_ts"):
                state.pop(k, None)
        state.setdefault("used", []).append(c["nonce"])
        state.pop("pending", None)
        if queued and st in (409, 429):
            # Faucet đã NHẬN yêu cầu này (grant_pending: đang xếp hàng cấp) rồi chặn gửi lại: coi là ĐÃ NHẬN, xin lại sau
            # REFILL_RETRY (kiểm chi trước khi xin). Testnet 30/11 07:04Z: grant_pending x3 rồi 429 -> 10 FLOP về ví 07:05Z, nhưng lịch coi là bị từ
            # chối và sẽ xin lại (bị từ chối) mỗi giờ suốt 24 giờ.
            state["last_ok_ts"] = int(now)
            state["next_ts"] = int(now) + REFILL_RETRY
            state["last_refusal"] = f"{st}:{reason} (sau grant_pending)"
            return f"granted-queued:{st}"
        dflt = REFUSE_WAIT_BY_REASON.get(reason) or (3600 if st == 429 else fac.REFUSE_MIN)
        if state.pop("busy_nonce", None) == c["nonce"] and reason not in REFUSE_WAIT_BY_REASON and st != 429:
            dflt = BUSY_WAIT - int(t_now() - now)               # nonce bận bị ghi hỏng: không phải ví bị chặn; 20 phút từ ĐẦU đợt = khung kế tiếp
        state["next_ts"] = int(t_now()) + (max(60, wait) if wait is not None else dflt)     # từ lúc bị từ chối, không phải từ đầu đợt
        state["last_refusal"] = f"{st}:{reason}"
        return f"refused:{st}:{reason}"
    # vẫn bận sau cả đợt: lượt lịch sau thử lại CÙNG nonce — có khung: đầu khung kế tiếp; không: BUSY_WAIT từ đầu đợt
    if watch:                                               # canh tiếp ở lượt lịch kế; nhịp gửi giữ trong sent / hold_until
        state["next_ts"] = int(t_now())
        return "queue-closed" if shut else "busy-retry-later"
    nxt = fac.next_window_start(t_now(), window) if window is not None else now + BUSY_WAIT
    state["next_ts"] = max(nxt, now + slept + last_wait)    # không gửi sớm hơn giờ faucet hẹn
    return "queue-closed" if shut else "busy-retry-later"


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
    raw = (os.environ.get("FLOP_FAUCET_CLAIM_WINDOW") or HOME_WINDOW).strip().lower()
    sync = home_sync()
    out = run(doc, state, time.time(), window=fac.claim_window(raw), clock=time.time, watch=raw == "all",
              save=lambda: _save(sf, state), sync=sync, keep=home_keep(), post=http_post_sync if sync else http_post,
              wallet_fn=wallet_state)
    state["used"] = list(state.get("used") or [])[-400:]
    state["last_outcome"], state["at"] = out, int(time.time())
    _save(sf, state)
    nxt = int(state.get("next_ts") or 0)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime())} {out}"
          + (f" | lần sau ~{time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(nxt))}" if nxt else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
