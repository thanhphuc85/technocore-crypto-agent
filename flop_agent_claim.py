"""
flop_agent_claim.py — nhận FLOP TESTNET qua làn agent của faucet (GATED, mặc định tắt).

Theo hướng dẫn CHÍNH THỨC (flop.network/llms.txt, mục "Get Testnet FLOP", 2026-11-25):
  1. GET <faucet>/chain phải báo network=testnet và genesisHash = hash block 0 của testnet.
  2. GET <faucet>/limits phải có faucet.status=open và faucet.agent.claimPath.
  3. Ký bằng KHOÁ CỦA CHÍNH VÍ chuỗi UTF-8 `flop-faucet-agent/v1|<genesis>|<address>|<nonce>`
     (nonce thập phân, tối đa 19 chữ số).
  4. POST <faucet><claimPath> JSON {"address", "nonce", "signature": "0x<hex>"} (+ "async": true khi /chain báo
     asyncClaims; 202 + biên nhận -> hỏi <claimPath>/status, mỗi lượt một lần, tới included/finalized/transfer_failed).
Gửi lại CÙNG nonce trả cùng giao dịch, không bao giờ trả hai lần -> nonce chỉ đổi khi yêu cầu trước
đã có kết quả cuối (cấp / từ chối / `faucet_busy`). Nạp lại (11/12) = 2 x FLOP đã chi cho kênh từ lần nhận trước, tối thiểu 10, trần 1000 / 24 giờ, không còn chờ 24 giờ; cần đã chi >= 0.425 FLOP cho miner.

Ví = khoá ed25519 (DID). Ký thô trước; faucet báo sai chữ ký thì thử MỘT lần bản bọc `<Bytes>..</Bytes>`
(kiểu signRaw của polkadot-js, network#1255) với nonce mới; cả hai sai -> dừng 7 ngày và báo, không gõ lặp.

KHÔNG ghi sổ cái: sổ testnet chỉ bật cùng TESTNET_ENABLED (cùng lúc gateway testnet). Số dư thật nằm trên chain;
module chỉ lưu lịch sử claim (tx) trong state để báo cáo.

Env (Repo Variables):
  FLOP_FAUCET_AGENT_CLAIM      on -> bật (mặc định tắt).
  FLOP_FAUCET_TESTNET_URL      gốc faucet testnet (mặc định https://faucet.flop.network).
  FLOP_FAUCET_TESTNET_GENESIS  genesis testnet phải khớp (mặc định hash công bố 2026-11-24).
  FLOP_FAUCET_BUSY_TRIES       số lần gửi trong MỘT lượt khi faucet bận (mặc định 1 = như cũ; tối đa 30). >1 -> giống
                               máy nhà (tools/send_presigned_claim.py): cách nhau BUSY_PAUSE_SEC, hết đợt nghỉ
                               BUSY_BURST_WAIT tính từ đầu đợt.
"""

import os
import time

KEY = "testnet_claim"
DEFAULT_URL = "https://faucet.flop.network"
DEFAULT_GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"
PREFIX = "flop-faucet-agent/v1"
DAY = 86400
WAIT_MAX = 2 * DAY                 # hẹn xa hơn 2 ngày = rác, kẹp lại
SIG_FAIL_PAUSE = 7 * DAY
REFUSE_MIN = 6 * 3600              # bị từ chối không kèm giờ chờ -> thử lại sau ≥ 6 giờ
# Hướng dẫn chính thức (llms.txt, 08/12): "A `faucet_busy` refusal means nothing was paid. A full queue can [...]
# withdraw an unsigned grant and record its nonce as failed. Wait `retryAfterSeconds`, then sign a higher nonce."
# -> faucet_busy là kết quả CUỐI: bỏ nonce, lượt sau ký nonce mới (cao hơn). NGOẠI LỆ (llms.txt 10/12): kèm
# `queue: "busy"` (edge/proxy đầy, chưa tới faucet) -> giữ nonce, chờ Retry-After, gửi lại đúng yêu cầu. Fork huongswt 07/12: 129 lượt liền gửi
# lại cùng nonce khi bận. Faucet không báo giờ chờ -> BUSY_RETRY.
BUSY_RETRY = 300
# ĐỢT GỬI KHI BẬN (FLOP_FAUCET_BUSY_TRIES > 1): gửi lại trong cùng lượt. Cách nhau 20 giây, đợt kế 20 phút tính từ đầu đợt,
# hai làn so le theo khung giờ. Tối đa 30 lần như máy nhà (26/12, trước 15): làn này gửi xong 15 lần ở phút 18–19 rồi bỏ trống ~2 phút cuối
# khung 11–1; nay gửi tới hết khung (~22 lần), không lấn khung máy nhà. Faucet thường hẹn 21–36 giây, nên nhịp này
# sớm hơn giờ hẹn vài giây. TỪ 30/12 (chủ ví): CHỜ ĐÚNG GIỜ HẸN (llms.txt: "wait `Retry-After`"), không dưới BUSY_PAUSE_SEC;
# mỗi đợt ~17 lần thay vì ~24. Về lại nhịp cũ: BUSY_HONOR_OVER = 60.
# SÁT NGƯỠNG CHẶN: máy nhà 02–03/12 bị Cloudflare chặn 1 giờ khi 22 POST / ~18 phút và 32 POST / ~15 phút. Máy nhà gửi ~24 lần
# mỗi 20 phút từ 25/12 tối chưa bị chặn. KHÔNG tăng nhịp thêm; bị 429 lại thì đặt FLOP_FAUCET_BUSY_TRIES về 15.
BUSY_TRIES_MAX = 30
# Nghỉ giữa hai lần gửi, cũng là mức tối thiểu (01/12 faucet hẹn 1 giây, làm theo thì lần thứ 4 bị Cloudflare chặn).
BUSY_PAUSE_SEC = 20
BUSY_HONOR_OVER = 60                # hẹn trên ngần này giây thì chờ đủ giờ hẹn; 31/12 chủ ví: về lại 60 như 29/12 (30/12: 0 = chờ đúng giờ hẹn)
BUSY_BURST_WAIT = 1200
# Từ chối không kèm giờ chờ, theo lý do (mặc định REFUSE_MIN): `transfer_failed` "is final and unpaid: sign a higher
# nonce" -> 15 phút; `agent_spend_missing` (lần nhận trước chưa chi cho miner) -> 2 giờ: agent thường chi ngay sau khi
# mở được kênh, 6 giờ làm trễ cả lượt nhận; vẫn tối đa ~12 lần/ngày nếu agent kẹt.
REFUSE_WAIT_BY_REASON = {"transfer_failed": 900, "transfer_preparation_failed": 900, "agent_spend_missing": 1800}
# LUẬT NẠP LẠI MỚI (faucet.flop.network, 11/12): "Refills scale at 2x finalized gross compute-channel spend, with a
# 10 FLOP minimum and a 1000 FLOP per-account rolling 24h cap [...] Qualifying refills have no address cooldown." ->
# không còn chờ 24 giờ: sau mỗi lần nhận, xin lại sau REFILL_RETRY; chưa chi đủ 0.425 FLOP từ lần nhận trước thì faucet
# trả `agent_spend_missing` (chờ 30 phút). Faucet tự quyết có cấp hay không nên không thành xin dồn dập.
# 01/01: 1800 -> 300. Phiên dồn ví xong sau 8 phút (10:37Z) mà cả hai làn nghỉ tới 11:01Z, mất gần ba khung xin; quỹ chung cạn lúc ~11:30Z.
# Xin sớm đã có hai chốt chặn: chưa chi đủ (spend_short) và còn phiên / ví còn tiền (spend_hold).
REFILL_RETRY = 300
# 24/12: kiểm đã chi đủ TRƯỚC khi gửi, như máy nhà (chưa đủ thì faucet chắc chắn từ chối `agent_spend_missing`; 01:36Z làn
# này gửi 5 lần vô ích). Hẹn ngắn: lượt agent kế kiểm lại, vì kênh có thể được trả bất cứ lúc nào.
REFILL_MIN_SPEND = 0.425           # minerPaid (85% escrow của kênh PAID) tối thiểu từ lần nhận trước
PAID_SHARE = 0.85                  # explorer danh sách kênh không kèm minerPaid -> ước 85% escrow
SPEND_RETRY = 300
NETWORK_RETRY = 900                # lỗi mạng / 5xx -> 15 phút, GIỮ nonce (gửi lại an toàn)
# Lỗi ở bước ĐỌC /chain, /limits: lượt này chưa gửi gì nên thử lại sớm không tạo đơn trùng. 01/01 08:07Z: một lần hết giờ chờ
# làm làn này nghỉ 15 phút và lỡ trọn khung xin 08:11-08:21Z.
READ_RETRY = 60
# Ví đã cạn mà còn phiên (hoặc bước mua của lượt này chưa kịp báo ví cạn, 01/01 07:58Z): xem lại sớm. Hẹn 5 phút thì lượt agent kế (cũng 5 phút)
# hay tới trước giờ hẹn vài giây và bỏ qua luôn khung xin đó.
HOLD_RETRY = 60
CLOSED_RETRY = 1800                # faucet đóng / hết tiền -> 30 phút
MAX_AMOUNT = 10000.0               # trần mỗi ví / 24 giờ từ 30/12 (trước 1000); số lớn hơn mức này là đơn vị sai -> không tin
# Khoản người khác chuyển vào NHỎ hơn mức này không phải faucet (faucet cấp 10 / 25 FLOP). Testnet 29/11 08:32Z: một ví
# lạ chuyển 0.001 FLOP vào ví agent -> bị đọc thành "đã nhận faucet", lịch xin tự hoãn 24 giờ dù chưa nhận gì.
MIN_GRANT = 1.0
# Nonce chưa có kết quả cuối (5xx/mạng) giữ tối đa chừng này rồi đổi nonce mới. Testnet 26/11: faucet trả 502 cho
# mọi lần gửi nhưng VẪN chuyển 10 FLOP lúc 19:25Z -> agent giữ nonce cũ mãi, không biết đã nhận. Đổi nonce an toàn:
# faucet tự giới hạn 10 FLOP / ví / 24 giờ nên không thể trả hai lần.
NONCE_MAX_AGE = 6 * 3600
# LÀN BẤT ĐỒNG BỘ (llms.txt "Get Testnet FLOP", 10/12): /chain báo `asyncClaims: true` -> POST kèm "async": true;
# faucet trả 202 {status: "pending", receipt, Retry-After}; hỏi GET <claimPath>/status với "Authorization: Bearer
# <receipt>" tới khi 200 (included / finalized) hoặc 502 (transfer_failed). Lượt agent không ngủ chờ: mỗi lượt (5 phút)
# hỏi MỘT lần. Biên nhận chỉ nằm trong state (cache Actions), không in ra log / Telegram, không đưa vào URL.
ASYNC_DONE = ("included", "finalized")
# HỎNG THẬT hay CHƯA RÕ (SDK chính thức, dist/faucet.js): hỏi biên nhận mà nhận 5xx thì chỉ `transfer_failed` là kết quả
# cuối (không trả, ký nonce cao hơn); 502/503/504 không kèm lý do đó là lỗi đường truyền, khoản cấp vẫn có thể đang chờ.
# Trước 23/12 mọi 502 đều bị ghi "transfer_failed" và bỏ biên nhận. Chưa rõ -> giữ biên nhận, hỏi lại tối đa UNCLEAR_MAX,
# rồi bỏ biên nhận và gửi lại CÙNG nonce (faucet hứa cùng nonce không trả hai lần).
FINAL_FAILURES = ("transfer_failed", "transfer_preparation_failed")
UNCLEAR_MAX = 900
# RIÊNG 502 KHÔNG KÈM LÝ DO (25/12, như máy nhà từ #443/#444): Cloudflare thay nội dung 502 của faucet nên mất chữ `transfer_failed`; llms.txt:
# ở đường này 502 = hỏng, "sign a higher nonce". Chữ ký cũ gửi lại được nhận 5 lần (24-25/12), hỏng cả 5. Nên: hỏi lại ở lượt sau, cách
# ít nhất RENEW_AFTER giây; vẫn 502 thì bỏ nonce cũ, đợt kế ký nonce mới. Ví phải đọc được và chưa có tiền về; không đọc được thì đợi tới UNCLEAR_MAX.
RENEW_AFTER = 60
# GIỮ ĐƠN QUA 502 (FLOP_FAUCET_KEEP_CLAIM=on; chủ ví 27/12: làm theo cách của github.com/kriptolia/flop-agent): 502 trống chưa phải là
# hỏng. Giữ biên nhận, vừa hỏi biên nhận vừa gửi lại ĐÚNG đơn cũ; chỉ bỏ đơn, ký nonce mới khi đã 502 suốt HOLD_502_SEC và ít nhất
# HOLD_502_READS lần mà không lần nào faucet nói "đang chờ" / "đã trả". network#4422 (27/12): 7/8 đơn từng gặp 502 vẫn có tiền.
# 28/12 (chủ ví): 30 phút -> 6 giờ. network#4422, một ví ghi lại 11 đơn: 7/8 đơn gặp 502 vẫn có tiền, sau 32 phút tới 16 giờ; #4585: 26,7 giờ.
# Ngày 27/12 máy nhà bỏ 4 đơn ở mốc 30 phút.
# 30/12 (chủ ví): 6 giờ -> 4 giờ; bảng 11 đơn trong #4422: 6 / 7 đơn có tiền sau khi gặp 502 đã có trong 4 giờ.
HOLD_502_SEC = 4 * 3600
HOLD_502_READS = 5
# HAI LÀN DÙNG CHUNG MỘT ĐƠN (28/12, chủ ví; đi kèm KEEP_CLAIM): faucet từ chối số thứ tự thấp hơn số nó đã nhận, nên mỗi làn một số thì
# làn này làm hỏng đơn của làn kia (409 năm lần, 26-27/12). Cả hai làn tự tính ra CÙNG một số từ giờ và lần nhận tiền gần nhất trên chain:
# khung chữ ký ký sẵn đầu tiên sau lần nhận đó, đổi mỗi SHARED_BLOCK. Lệch nhau thì làn thấp hơn nhận 409 kèm số của làn kia và dùng
# luôn số đó (shared_adopt); faucet không trả hai lần cho cùng một số.
SLOT_SEC, SLOT_OFFSET = 300, 240           # chữ ký sẵn của máy nhà ở phút :04 / :09 / ... / :59 (ký 5 phút một cái từ 29/12; trước 20 phút)
SHARED_BLOCK = 12 * 3600
KEEP_NONCE_AGE = SHARED_BLOCK + HOLD_502_SEC      # giữ một số tối đa chừng này kể từ khung của nó
# Đơn đồng bộ hết giờ chờ (faucet giữ kết nối rồi không trả lời): giữ nonce trong đợt; sau ngần này giây mà ví đọc được vẫn
# chưa có tiền thì ký nonce mới. Giữ mãi thì làn kia lọt cửa với nonce cao hơn là nó vô dụng (26/12: giữ 3 giờ, nhận 409).
TIMEOUT_RENEW = 300
# Không đọc được ví (explorer hỏng): đợi thêm UNREAD_EXTRA giây rồi cũng đổi. 29/12: explorer 503, máy nhà giữ nonce 00:24 qua hai
# đợt trong khi làn kia đã gửi 00:31 -> 01:10 lọt cửa thì nhận 409. Tiền (nếu có) về trong ~5 phút; faucet tự chặn trả hai lần
# (cần chi mới từ lần nhận gần nhất). 600 giây tính từ lúc hết giờ chờ = kịp đầu đợt kế của máy nhà.
UNREAD_EXTRA = 300
# GỬI ĐỒNG BỘ (FLOP_FAUCET_SYNC=on, 26/12): không kèm "async", faucet giữ kết nối tới khi có kết quả nên không qua làn biên
# nhận. Lý do thử: 24-26/12 đơn async được nhận 23 lần chỉ 3 lần có tiền, trong khi faucet vẫn trả ~200 ví mỗi 2 phút.
# Hết giờ chờ / mất phản hồi = chưa rõ -> gửi lại CÙNG nonce (llms.txt). 502 không kèm lý do -> dừng đợt, lượt sau đọc ví:
# chưa có tiền thì ký nonce mới (cùng luật RENEW_AFTER với làn async).
SYNC_POST_TIMEOUT = 100
ASYNC_POLL_MIN = 60                # hẹn lượt hỏi kế tiếp tối thiểu (agent chạy ~5 phút một lượt)
_TRANSFERS = {"transfer", "transferkeepalive", "transferallowdeath"}
_BATCHES = {"batch", "batchall", "forcebatch"}
_PLANCK = 10 ** 18


def enabled() -> bool:
    return os.environ.get("FLOP_FAUCET_AGENT_CLAIM", "").strip().lower() in ("1", "true", "on", "yes")


def sync_claims() -> bool:
    """Làn GitHub gửi đơn đồng bộ (không kèm "async")? Mặc định tắt."""
    return os.environ.get("FLOP_FAUCET_SYNC", "").strip().lower() in ("1", "true", "on", "yes")


def keep_claim() -> bool:
    return os.environ.get("FLOP_FAUCET_KEEP_CLAIM", "").strip().lower() in ("1", "true", "on", "yes")


def renew_due(s502, nonce, now: float, wallet_read: bool) -> bool:
    """Đơn đồng bộ `nonce` chưa rõ kết quả (`s502` = [nonce, mốc]) đã đủ lâu để thay bằng đơn mới?"""
    return (isinstance(s502, list) and len(s502) == 2 and s502[0] == nonce
            and now - s502[1] >= RENEW_AFTER + (0 if wallet_read else UNREAD_EXTRA))


def bare_502(rec: dict, now: float) -> bool:
    """Đếm một lần hỏi biên nhận gặp 502 không kèm lý do. True = đã đủ lâu và đủ nhiều: coi như faucet bỏ đơn này."""
    old = rec.get("bare502")
    ok = isinstance(old, list) and len(old) == 2 and all(isinstance(x, (int, float)) for x in old) and old[0] <= now
    first, reads = (old[0], old[1] + 1) if ok else (int(now), 1)
    rec["bare502"] = [first, reads]
    return now - first >= HOLD_502_SEC and reads >= HOLD_502_READS


def busy_tries() -> int:
    """FLOP_FAUCET_BUSY_TRIES -> 1..BUSY_TRIES_MAX (trống / sai = 1: mỗi lượt gửi một lần như cũ)."""
    try:
        n = int(os.environ.get("FLOP_FAUCET_BUSY_TRIES", "").strip() or 1)
    except ValueError:
        return 1
    return max(1, min(n, BUSY_TRIES_MAX))


def base_url() -> str:
    return (os.environ.get("FLOP_FAUCET_TESTNET_URL", "").strip() or DEFAULT_URL).rstrip("/")


def expected_genesis() -> str:
    return (os.environ.get("FLOP_FAUCET_TESTNET_GENESIS", "").strip() or DEFAULT_GENESIS).lower()


def message(genesis: str, address: str, nonce: str) -> bytes:
    return f"{PREFIX}|{genesis}|{address}|{nonce}".encode("utf-8")


def sign(wallet_priv, msg: bytes, wrapped: bool) -> str:
    data = b"<Bytes>" + msg + b"</Bytes>" if wrapped else msg
    return "0x" + wallet_priv.sign(data).hex()


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _wait_s(resp_headers, body) -> int:
    """Giây chờ do faucet báo (retryAfterSeconds / Retry-After), kẹp [0, WAIT_MAX]; không có -> None."""
    v = _num((body or {}).get("retryAfterSeconds")) if isinstance(body, dict) else None
    if v is None:
        v = _num((resp_headers or {}).get("Retry-After"))
    return None if v is None else int(max(0, min(v, WAIT_MAX)))


def busy_pause(wait) -> tuple:
    """Nghỉ bao lâu trước lần gửi kế -> (giây, ghi chú cho log). `wait` = số giây faucet hẹn (None = không hẹn)."""
    if wait is None:
        return BUSY_PAUSE_SEC, "faucet không hẹn"
    return (max(BUSY_PAUSE_SEC, int(wait)) if wait > BUSY_HONOR_OVER else BUSY_PAUSE_SEC), f"faucet hẹn {int(wait)}s"


# CANH LÚC FAUCET MỞ (chủ ví 23/12): trang faucet chỉ hiện "Open for agent claims" khi hàng đợi đang nhận, đã đọc được khối
# mới nhất và khâu ký không bị giữ (/limits, cùng điều kiện với mã của trang). Đo 23/12 13:14–13:21Z: hàng đợi đóng hơn 6 phút
# liền, mọi yêu cầu gửi lúc đó đều bận. Trong đợt gửi: đang đóng thì hỏi lại /limits mỗi OPEN_POLL_SEC giây, mở mới gửi; lần hỏi
# không tính vào số lần gửi.
OPEN_POLL_SEC = 10
# 30/12 (chủ ví): faucet vừa mở thì chờ thêm chừng này rồi mới gửi. Đo ở flop-labs/network#4585: một đơn chỉ được giữ ~120 giây, còn đợt
# trả được ký ~145 giây sau khi mở và lấy 200 đơn cũ nhất còn hạn -> đơn vào ngay lúc mở hết hạn trước khi ký (4/12 lần nhận gần đây của
# mình rơi vào đó, không lần nào ra tiền). Trong lúc chờ mà đóng lại thì lần mở kế gửi ngay, để cửa ngắn không bị lỡ mãi.
# Tự đo /limits 30/12 15:42-15:54Z, 4 lần mở: mở 90-97 giây, hai lần mở cách nhau 141, 149 (và 274) giây; đơn rơi khỏi hàng từ giây ~116-133.
# Chu kỳ 149 giây: đơn vào trước giây 29 là hết hạn; từ giây 30 tới 75 chỉ thêm ~165 đơn (< 200 chỗ) -> gửi quanh giây 35-45.
# 31/12 (chủ ví: về lại cách 29/12, ngày cuối còn ra tiền; từ khi chờ 35 giây: 159 lần gửi, 0 lần được nhận): 0 = gửi ngay khi mở.
OPEN_SETTLE_SEC = 0
HALT_RETRY = 30                    # đợt gửi bị cắt vì phiên mua đã xong -> lượt agent kế gửi tiếp


def closed_reason(lim) -> str:
    """Vì sao faucet đang KHÔNG nhận yêu cầu theo /limits; '' = đang mở, hoặc không đủ dữ liệu để biết (cứ gửi như cũ)."""
    lim = lim if isinstance(lim, dict) else {}
    fau = lim.get("faucet") if isinstance(lim.get("faucet"), dict) else {}
    agent = fau.get("agent") if isinstance(fau.get("agent"), dict) else {}
    queue = agent.get("queue") if isinstance(agent.get("queue"), dict) else {}
    svc = lim.get("claimService") if isinstance(lim.get("claimService"), dict) else {}
    why = []
    if fau.get("status") not in (None, "open"):
        why.append(f"faucet {str(fau['status'])[:30]}")
    if queue.get("accepting") is False:
        why.append("hàng đợi đóng")
    if svc.get("indexerReady") is False:
        why.append("chưa đọc được khối mới")
    if lim.get("signingHeld") is True:
        why.append("khâu ký bị giữ")
    return ", ".join(why)


def wait_open(fetch, nap, can_wait, log, poll: int = OPEN_POLL_SEC) -> str:
    """Chờ tới khi faucet nhận yêu cầu. `fetch() -> (status, /limits)`, `nap(giây)`, `can_wait(giây)` = còn giờ để chờ thêm.
    -> '' = gửi được (đang mở / không đọc được /limits); lý do đóng = hết giờ mà vẫn đóng."""
    said, settled = None, False
    while True:
        try:
            st, lim = fetch()
        except Exception:
            st, lim = 0, None
        why = closed_reason(lim) if st == 200 else ""
        if not why:
            if OPEN_SETTLE_SEC > 0 and said and not settled and st == 200 and can_wait(OPEN_SETTLE_SEC):
                log(f"[claim] faucet mở lại — chờ {OPEN_SETTLE_SEC}s rồi gửi")
                said, settled = None, True
                nap(OPEN_SETTLE_SEC)
                continue
            if said:
                log("[claim] faucet mở lại — gửi")
            return ""
        if not can_wait(poll):
            return why
        if why != said:
            log(f"[claim] faucet đang đóng ({why}) — chờ mở, hỏi lại mỗi {poll}s")
            said = why
        nap(poll)


def shared_nonce(now: float, last_grant, floor=0):
    """Số thứ tự chung của hai làn (chuỗi mili giây), cao hơn `floor`; None = chưa có khung nào hợp lệ."""
    now, last = int(now), int(last_grant or 0)
    start = SLOT_OFFSET
    if last and 0 <= now - last < DAY:
        # sau lần nhận hơn 2 phút: bước tìm tiền trên chain lùi 120 giây, không được nhầm khoản cũ là của đơn mới
        start += -(-(last + 130 - SLOT_OFFSET) // SLOT_SEC) * SLOT_SEC
    if start > now:
        return None
    start += (now - start) // SHARED_BLOCK * SHARED_BLOCK
    # Số đó đã dùng: khung THẤP NHẤT cao hơn mốc (30/12, trước: khung mới nhất). Hai làn cầm hai số khác nhau thì làn thấp chỉ nhận 409 rồi dùng số
    # của làn kia; còn số cao hơn mức cần thiết mà lọt cửa sau thì đè mất đơn làn kia đang giữ.
    after = SLOT_OFFSET + ((int(floor or 0) // 1000 - SLOT_OFFSET) // SLOT_SEC + 1) * SLOT_SEC
    start = max(start, after)
    return str(start * 1000) if start <= now else None


def shared_adopt(mine, theirs, now: float) -> bool:
    """409: `theirs` là số của làn kia (cao hơn, đúng khung chữ ký, còn hạn) -> làn này dùng luôn số đó."""
    try:
        mine, theirs = int(mine), int(theirs)
    except (TypeError, ValueError):
        return False
    t, ms = divmod(theirs, 1000)
    return theirs > mine and not ms and (t - SLOT_OFFSET) % SLOT_SEC == 0 and now - KEEP_NONCE_AGE - HOLD_502_SEC < t <= now + 300


def _new_nonce(rec: dict, now: float) -> str:
    n = int(now * 1000)
    for k in ("last_nonce", "nonce_floor"):
        try:
            n = max(n, int(rec.get(k) or 0) + 1)
        except (TypeError, ValueError):
            pass
    return str(n)


# KHUNG GIỜ XIN (chủ ví chọn 13/12): hai làn (máy nhà + Actions) dùng CHUNG một tài khoản faucet; gửi cùng lúc thì nonce
# đè nhau (409 nonce_reused). Chia chu kỳ WINDOW_PERIOD (20 phút, theo giờ UTC) thành hai khung riêng: mỗi làn chỉ GỬI
# yêu cầu xin trong khung của mình (hỏi trạng thái async thì lúc nào cũng được). "a-b" = phút a tới phút b trong chu kỳ
# 20 phút, b < a = vắt qua đầu chu kỳ (vd "14-4" = phút 14..20 và 0..4). Lần gửi cuối phải trước hết khung SEND_MARGIN giây
# (một yêu cầu có thể chờ tới 30 giây). Trống / "off" / sai = không giới hạn (forks không đổi hành vi).
WINDOW_PERIOD = 1200
SEND_MARGIN = 35


def claim_window(raw):
    """"a-b" (phút trong chu kỳ 20 phút) -> (giây đầu, giây cuối); trống / off / sai -> None."""
    raw = str(raw or "").strip().lower()
    if not raw or raw in ("off", "0", "none"):
        return None
    try:
        a, b = (int(x) for x in raw.split("-", 1))
    except ValueError:
        return None
    if not (0 <= a < 20 and 0 <= b <= 20) or a % 20 == b % 20:
        return None
    return a * 60, (b % 20) * 60


def env_window():
    return claim_window(os.environ.get("FLOP_FAUCET_CLAIM_WINDOW", ""))


def _win_rel(t: float, w) -> tuple:
    """(giây đã qua kể từ đầu khung gần nhất, độ dài khung)."""
    a, b = w
    return (t % WINDOW_PERIOD - a) % WINDOW_PERIOD, ((b - a) % WINDOW_PERIOD) or WINDOW_PERIOD


def in_window(t: float, w) -> bool:
    """Được GỬI yêu cầu xin lúc t? (w None = luôn được)."""
    if w is None:
        return True
    rel, length = _win_rel(t, w)
    return rel < length - SEND_MARGIN


def next_window_start(t: float, w) -> int:
    """Giờ bắt đầu khung KẾ TIẾP sau t (khung đang mở thì là khung sau nó)."""
    rel, _ = _win_rel(t, w)
    return int(t - rel + WINDOW_PERIOD + 0.999)


def failure_reason(body) -> str:
    """Lý do hỏng cuối cùng (FINAL_FAILURES) faucet nói rõ ở `reason` hoặc `status`; '' nếu không nói."""
    body = body if isinstance(body, dict) else {}
    return next((str(body.get(k)) for k in ("reason", "status") if body.get(k) in FINAL_FAILURES), "")


def answer_note(body, receipt=None) -> str:
    """Lý do faucet trả, gọn một dòng để ghi log; 'không kèm lý do' khi không phải JSON. Che biên nhận nếu bị nhắc lại."""
    if not isinstance(body, dict):
        return "không kèm lý do"
    parts = [str(body[k]) for k in ("reason", "status", "error") if isinstance(body.get(k), str) and body[k]]
    out = " | ".join(dict.fromkeys(" ".join(p.split()) for p in parts))
    if receipt and len(str(receipt)) >= 8:              # biên nhận thật là 0x + 32 ký tự hex
        out = out.replace(str(receipt), "…")
    return out[:120] or "không kèm lý do"


def receipt_unclear(rec: dict, now: float) -> bool:
    """Ghi nhận một lần hỏi biên nhận không ra kết quả. True = đã quá UNCLEAR_MAX từ lần đầu: thôi hỏi, gửi lại cùng nonce."""
    first = _num(rec.get("unclear_ts"))
    if first is None or first > now:
        rec["unclear_ts"] = int(now)
        return False
    return now - first >= UNCLEAR_MAX


def nonce_floor(body) -> int:
    """409 nonce_reused: faucet báo "sign a nonce greater than N" -> N (không có -> 0)."""
    import re
    body = body if isinstance(body, dict) else {}
    for k in ("minNonce", "nonceFloor", "lastNonce"):
        try:
            v = int(str(body.get(k) or "").strip())
            if v > 0:
                return v
        except ValueError:
            pass
    m = re.search(r"greater than (\d+)", str(body.get("error") or "") + " " + str(body.get("message") or ""))
    return int(m.group(1)) if m else 0


def _same_account(a: str, b: str) -> bool:
    a, b = str(a or ""), str(b or "")
    if a == b:
        return bool(a)
    try:
        import flop_gateway as fg
        pa, pb = fg.account_pubkey(a), fg.account_pubkey(b)
        return pa is not None and pa == pb
    except Exception:
        return False


def _planck(v):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def incoming_grants(txs, address: str) -> list:
    """Các khoản FLOP NGƯỜI KHÁC chuyển vào `address` trong giao dịch explorer (/api/accounts/<ví>/transactions):
    balances.transfer* trực tiếp hoặc nằm trong utility.batch/batchAll (faucet gộp nhiều ví một giao dịch).
    Trả [{"ts": giây, "amount": FLOP, "tx": hash}]."""
    out = []
    for t in txs or []:
        if not isinstance(t, dict) or t.get("success") is not True or _same_account(t.get("sender"), address):
            continue
        try:
            ts = int(t.get("timestamp")) // 1000
        except (TypeError, ValueError):
            continue
        sec, meth, params = str(t.get("section") or "").lower(), str(t.get("method") or "").lower(), t.get("params")
        calls = []
        if sec == "utility" and meth in _BATCHES and isinstance(params, list) and params and isinstance(params[0], list):
            calls = [c for c in params[0] if isinstance(c, dict)]
        elif sec == "balances" and meth in _TRANSFERS:
            calls = [{"section": sec, "method": meth, "args": params}]
        total = 0
        for c in calls:
            if str(c.get("section") or "").lower() != "balances" or str(c.get("method") or "").lower() not in _TRANSFERS:
                continue
            a = c.get("args")
            if isinstance(a, list) and len(a) >= 2:
                dest, value = a[0], a[1]
            elif isinstance(a, dict):
                dest, value = a.get("dest"), a.get("value")
            else:
                continue
            if isinstance(dest, dict):
                dest = dest.get("Id") or dest.get("id")
            v = _planck(value)
            if v and v > 0 and _same_account(dest, address):
                total += v
        if total:
            out.append({"ts": ts, "amount": total / _PLANCK, "tx": str(t.get("hash") or "")[:80]})
    return out


def paid_total(rows, since_ts: float) -> float:
    """minerPaid (FLOP) của các kênh PAID settle SAU `since_ts` trong danh sách kênh explorer của ví."""
    tot = 0.0
    for x in rows or []:
        if not isinstance(x, dict) or x.get("paymentStatus") != "PAID":
            continue
        try:
            if int(x.get("updatedAt") or 0) // 1000 <= since_ts:
                continue
            paid = x.get("minerPaid")
            tot += int(paid) / 1e18 if paid else int(x.get("escrow") or 0) / 1e18 * PAID_SHARE
        except (TypeError, ValueError):
            continue
    return tot


def last_grant(rec: dict, address: str, now: float, grants_fn) -> int:
    """Giờ của lần nhận gần nhất, tính cả khoản do làn máy nhà nhận (đọc on-chain); 0 = chưa từng."""
    last = int(rec.get("last_ok_ts") or 0)
    if grants_fn is not None:
        try:
            last = max([last] + [int(g["ts"]) for g in incoming_grants(grants_fn(address), address)
                                 if g["ts"] <= now and MIN_GRANT <= g["amount"] <= MAX_AMOUNT])
        except Exception:
            pass                                 # không đọc được giao dịch: dùng lần nhận làn này tự ghi
    return last


def spend_short(rec: dict, address: str, now: float, grants_fn, spend_fn):
    """Số FLOP đã chi từ lần nhận gần nhất khi CHƯA đủ để nạp lại, không thì None (đủ / không biết -> cứ xin, faucet quyết).
    Lần nhận gần nhất tính cả khoản do làn máy nhà nhận (đọc on-chain); quá 24 giờ hoặc chưa từng nhận -> không kiểm."""
    last = last_grant(rec, address, now, grants_fn)
    if not last or now - last >= DAY:
        return None
    try:
        spent = spend_fn(address, last)
    except Exception:
        return None
    return spent if spent is not None and spent < REFILL_MIN_SPEND else None


# CHẠY XONG HẾT PHIÊN MỚI XIN (31/12, chủ ví yêu cầu; từng dùng sáng 30/12, PR #474 - #477, bỏ ở #478): faucet trả max(10, 2 x cọc của các phiên
# ĐÃ ĐƯỢC TRẢ từ lần nhận trước), nên xin giữa chừng thì lần đó được ít hơn. Ví còn đủ mở phiên (>= CAN_SPEND) hoặc còn phiên đang chạy -> chưa
# xin, tối đa SPEND_HOLD giây kể từ lần cuối số dư đổi (tiền về / mở thêm phiên); quá mốc đó (phiên kẹt cọc, không có miner) thì vẫn xin.
# Không đọc được cả chain lẫn explorer -> xin như thường.
# FLOP: chừa 1,5 (FLOP_DIRECT_FEE_RESERVE) + phí mở giữ trước 1,275 (FLOP_DIRECT_FEE_PER_MULT 0.0102 x hệ số 100 x 1,25) + phiên nhỏ nhất 1 = 3,775.
CAN_SPEND = 3.8
# Phiên 120 lượt chạy tới ~107 phút; 299 phiên >= 100M G_n của mọi ví được trả sau 81 phút (giữa), 109 (p90), 125 (dài nhất) (đo 30/12).
SPEND_HOLD = 150 * 60
# 02/01: phiên ~5 giờ. Kênh mở trong một lượt CÒN ĐANG CHẠY thì chờ tới chừng này (GitHub cho một job tối đa 6 giờ); không biết lượt đó còn chạy
# không thì vẫn theo SPEND_HOLD.
SESSION_HOLD = 360 * 60
BUSY_FRESH = 45 * 60               # lần cuối đọc thấy còn phiên lâu cách đây chưa tới chừng này: explorer lỗi thì vẫn coi là còn
BALANCE_MOVED = 1.0                # số dư đổi chừng này giữa hai lần xem = tiền về hoặc vừa mở phiên: tính giờ lại từ đầu


SETTLE_GRACE = 15 * 60             # kênh "settling" vừa đổi trạng thái chừng này: có thể sắp được trả


def running_sessions(rows, now: float, alive=None) -> int:
    """Số phiên chưa chốt. `alive(lúc mở)` -> lượt agent mở phiên đó còn chạy không: True = tính tới SESSION_HOLD, None = không rõ, tính tới SPEND_HOLD.
    Phiên hỏng vẫn "open" trên chain tới hết hạn kênh (31/12: hỏng 09:00Z, cả hai làn chờ nó tới 11:05Z), nhưng phiên chỉ sống trong lượt đã
    mở nó: lượt xong thì phiên cũng xong, trừ kênh đang chốt dở (SETTLE_GRACE)."""
    n = 0
    for c in rows:
        status, opened = str(c.get("status") or ""), int(c.get("openedAt") or 0) / 1000
        if status not in ("open", "settling") or now - opened >= SESSION_HOLD:
            continue
        settling = status == "settling" and now - int(c.get("updatedAt") or 0) / 1000 < SETTLE_GRACE
        known = None if alive is None else alive(opened)               # None = không rõ
        n += bool(settling or (now - opened < SPEND_HOLD if known is None else known))
    return n


def spend_hold(state: dict, now: float, free, running, unread=None) -> int:
    """Còn phải chờ tối đa bao nhiêu giây cho các phiên xong (0 = xin được). Ghi mốc vào state["spending"] = [từ lúc nào, số dư lần xem trước]."""
    # `unread` = giờ chờ khi ví đã cạn mà không đọc được số phiên (None = SPEND_HOLD).
    # Explorer hay lỗi 503: đang chờ phiên mà không đọc được số phiên thì coi như phiên còn chạy (vẫn trong SPEND_HOLD).
    waiting = running is None and isinstance(state.get("spending"), (list, tuple))
    if free is None and running is None and not waiting:
        return 0
    if not ((free is not None and free >= CAN_SPEND) or running or waiting):
        state.pop("spending", None)
        state.pop("busy_at", None)
        return 0
    try:
        since, seen = (float(v) for v in state.get("spending"))
    except (TypeError, ValueError):
        since, seen = now, free if free is not None else 0.0
    if since > now or (free is not None and abs(free - seen) >= BALANCE_MOVED):
        since = now
    state["spending"] = [int(since), free if free is not None else seen]
    limit = unread if unread is not None and running is None and free is not None and free < CAN_SPEND else SPEND_HOLD
    busy = state.get("busy_at")
    if running:
        state["busy_at"] = int(now)
        limit = SESSION_HOLD
    elif running == 0:
        state.pop("busy_at", None)
    elif isinstance(busy, (int, float)) and 0 <= now - busy < BUSY_FRESH and limit == SPEND_HOLD:
        limit = SESSION_HOLD
    return max(0, int(since + limit - now))


def hold_note(free, running, left) -> str:
    return (f"wait-sessions: ví còn {'?' if free is None else f'{float(free):.2f}'} FLOP, {'?' if running is None else running} phiên đang chạy, "
            f"chờ tối đa {(int(left) + 59) // 60} phút")


def _trim(rec: dict) -> dict:
    rec["claims"] = list(rec.get("claims") or [])[-10:]
    return rec


def run_step(rec, wallet_priv, address: str, now: float, http_get, http_post, grants_fn=None, http_get_receipt=None,
             sleep=time.sleep, log=print, window=None, clock=None, spend_fn=None, halt=None, wallet_fn=None):
    """Một lượt. `http_get(url) -> (status, json|None)`, `http_post(url, body) -> (status, json|None, headers)`.
    `grants_fn(address)` -> giao dịch explorer gần đây của ví (None = không kiểm on-chain).
    `http_get_receipt(url, receipt) -> (status, json|None, headers)` hỏi trạng thái làn async (None = không dùng async).
    `spend_fn(address, ts)` -> FLOP đã trả miner từ `ts` (None = không biết): chưa đủ để nạp lại thì không gửi.
    `wallet_fn(address, now)` -> (số dư dùng được, số phiên đang chạy): còn phiên / ví còn chi được thì chưa xin (spend_hold).
    `sleep` / `log` chỉ dùng cho đợt gửi khi bận (FLOP_FAUCET_BUSY_TRIES > 1).
    `halt()` True = nơi gọi cần dừng đợt gửi sớm (phiên mua vừa xong): không gửi thêm, giữ rec sạch, hẹn lại sau HALT_RETRY.
    `window` (claim_window) = chỉ GỬI yêu cầu xin trong khung đó; `clock()` = giờ thật trong đợt (mặc định now + giây đã ngủ).
    Trả (rec mới, outcome, alert|None). Không ném lỗi mạng ra ngoài; rec luôn có `at` (luật blob bền)."""
    rec = dict(rec) if isinstance(rec, dict) else {}
    now_i = int(now)
    if now_i < int(rec.get("next_ts") or 0):
        return rec, "wait", None
    base = base_url()
    keep = keep_claim()

    def done(outcome, alert=None, retry=None):
        if retry is not None:
            rec["next_ts"] = now_i + int(retry)
        rec["at"] = now_i
        rec["last_outcome"] = outcome
        return _trim(rec), outcome, alert

    # Yêu cầu trước CHƯA có kết quả cuối (5xx/mạng, nonce còn giữ): faucet có thể đã chuyển tiền dù trả lỗi.
    # Kiểm on-chain: có khoản người khác chuyển vào ví từ lúc tạo nonce (nonce = mili giây lúc tạo) -> coi là đã nhận.
    def paid_late(nonce):
        """(kết quả done(...) nếu tiền của `nonce` đã vào ví, đã đọc được giao dịch của ví chưa)."""
        if grants_fn is None or not str(nonce).isdigit():
            return None, False
        born = int(nonce) // 1000
        known = {c.get("tx") for c in rec.get("claims") or [] if isinstance(c, dict)}
        try:
            txs = grants_fn(address)
            gs = incoming_grants(txs, address)
        except Exception:
            return None, False
        hit = sorted((g for g in gs if g["ts"] >= born - 120 and g["tx"] and g["tx"] not in known
                      and MIN_GRANT <= g["amount"] <= MAX_AMOUNT), key=lambda g: g["ts"])
        if not hit:
            return None, isinstance(txs, list)
        g = hit[0]
        for k in ("receipt", "bare502", "sync_502"):
            rec.pop(k, None)
        rec["nonce"] = None
        rec["last_ok_ts"] = g["ts"]
        rec.setdefault("claims", []).append({"ts": g["ts"], "amount": g["amount"], "tx": g["tx"], "tier": "onchain"})
        return done("claimed-onchain", retry=REFILL_RETRY,
                    alert=(f"✅ Faucet testnet: phản hồi lỗi nhưng {g['amount']:g} FLOP đã vào ví "
                           f"{address[:8]}…{address[-4:]} (tx {g['tx'][:18]}…) — ghi nhận.")), True

    pend = str(rec.get("nonce") or "")
    if pend:
        try:
            born = int(pend) // 1000
        except ValueError:
            born = None
        got, wallet_read = paid_late(pend)             # wallet_read: đọc được giao dịch của ví mà chưa thấy tiền về
        if got is not None:
            return got
        s502 = rec.get("sync_502")
        if not rec.get("receipt") and renew_due(s502, pend, now_i, wallet_read):
            log(f"[claim] đơn đồng bộ gặp 502 / hết giờ chờ, {'ví chưa có tiền' if wallet_read else 'không đọc được ví'} — ký nonce mới")
            rec["nonce"] = None
        # Đang đếm 502 thì mốc HOLD_502_SEC quyết định: số cũ mà mới lọt cổng vẫn được giữ đủ giờ.
        if born is not None and now_i - born > (KEEP_NONCE_AGE if keep else NONCE_MAX_AGE) and not (keep and rec.get("receipt") and rec.get("bare502")):
            rec["nonce"] = None                        # quá lâu không có kết quả cuối: nonce mới (faucet chặn trả 2 lần)
            rec.pop("receipt", None)
            rec.pop("bare502", None)
    if spend_fn is not None and not rec.get("nonce"):  # nonce còn giữ = yêu cầu dở dang: hỏi / gửi lại như cũ
        short = spend_short(rec, address, now, grants_fn, spend_fn)
        if short is not None:
            return done(f"wait-spend:{short:.3f}", retry=SPEND_RETRY)
    if wallet_fn is not None and not rec.get("receipt"):   # đơn đã được nhận thì theo tới cùng
        free, running = wallet_fn(address, now)
        # Làn này chỉ thấy running = None khi lượt của nó không mua gì: phiên không sống qua lượt mở nó, chỉ còn chờ kênh đang chốt.
        left = spend_hold(rec, now, free, running, SETTLE_GRACE)
        if left:
            return done(hold_note(free, running, left), retry=min(left, HOLD_RETRY if free is not None and free < CAN_SPEND else SPEND_RETRY))

    try:
        cs, chain = http_get(f"{base}/chain")
        ls, lim = http_get(f"{base}/limits")
    except Exception as e:
        return done(f"error-read:{type(e).__name__}", retry=READ_RETRY)
    chain = chain if isinstance(chain, dict) else {}
    gen = str(chain.get("genesisHash") or "").lower()
    if cs != 200 or ls != 200 or not chain.get("network") or not gen or not isinstance(lim, dict):
        # 25/12: faucet lỗi tạm (5xx / thân rỗng) từng bị ghi "chain-mismatch" và nghỉ 1 giờ -> đợt kế thử lại, giữ nonce.
        return done(f"error-read:http {cs}/{ls}", retry=READ_RETRY)
    if chain.get("network") != "testnet" or gen != expected_genesis():
        # Faucet đổi mạng / genesis khác -> KHÔNG ký (ký là cam kết địa chỉ cho chuỗi đó).
        return done(f"chain-mismatch:{chain.get('network')}:{gen[:10]}", retry=3600)
    fau = (lim or {}).get("faucet") if isinstance(lim, dict) else None
    fau = fau if isinstance(fau, dict) else {}
    agent = fau.get("agent") if isinstance(fau.get("agent"), dict) else {}
    path = agent.get("claimPath")
    if ls != 200 or fau.get("status") != "open" or not isinstance(path, str) or not path.startswith("/"):
        return done(f"faucet-closed:{fau.get('status')}", retry=CLOSED_RETRY)

    def granted(amount, tx, tier, how):
        amt = _num(amount)
        tx = str(tx or "")[:80]
        rec["nonce"] = None
        rec.pop("receipt", None)
        rec.pop("bare502", None)
        rec.pop("queued", None)
        rec["last_ok_ts"] = now_i
        rec.setdefault("claims", []).append({"ts": now_i, "amount": amt if amt is not None and amt <= MAX_AMOUNT
                                             else None, "tx": tx, "tier": str(tier or "")[:20]})
        shown = f"{amt:g}" if amt is not None and amt <= MAX_AMOUNT else "?"
        return done(how, alert=(f"✅ Faucet testnet: nhận {shown} FLOP vào ví {address[:8]}…{address[-4:]} "
                                f"(tx {tx[:18]}…). Agent sẽ mở kênh khi phí mạng thấp."),
                    retry=REFILL_RETRY)

    use_async = chain.get("asyncClaims") is True and http_get_receipt is not None and not sync_claims()
    status_url = f"{base}{path.rstrip('/')}/status"
    if rec.get("receipt") and rec.get("nonce") and http_get_receipt is not None:
        try:
            st, body, hdr = http_get_receipt(status_url, rec["receipt"])
        except Exception as e:
            return done(f"async-poll-error:{type(e).__name__}", retry=300)
        note = answer_note(body, rec["receipt"])
        body = body if isinstance(body, dict) else {}
        status = str(body.get("status") or body.get("reason") or "")[:40]
        wait = _wait_s(hdr, body)
        if st == 200 and status in ASYNC_DONE:
            rec.pop("unclear_ts", None)
            return granted(body.get("amount"), body.get("txHash"), body.get("tier"), f"claimed-async:{status}")
        failed = failure_reason(body)
        if failed:
            rec["nonce"] = None
            rec.pop("receipt", None)
            rec.pop("bare502", None)
            rec.pop("unclear_ts", None)
            log(f"[claim] faucet báo chuyển tiền hỏng ({st}): {note}")
            return done(f"refused:{st}:{failed}", retry=REFUSE_WAIT_BY_REASON[failed])
        if st == 202 or (st == 200 and status == "pending"):
            rec.pop("unclear_ts", None)
            rec.pop("bare502", None)
            return done(f"async-pending:{status or st}", retry=max(ASYNC_POLL_MIN, wait or 0))
        if st in (401, 403, 404, 410):
            rec.pop("receipt", None)               # biên nhận hết hiệu lực -> gửi lại CÙNG nonce bên dưới
            rec.pop("unclear_ts", None)
            rec.pop("bare502", None)
        elif keep and st == 502 and not status and wallet_read and bare_502(rec, now):
            first, reads = rec.pop("bare502")
            rec["nonce"] = None
            rec.pop("receipt", None)
            log(f"[claim] biên nhận 502 suốt {int(now - first) // 60} phút ({reads} lần), ví chưa có tiền — bỏ đơn cũ, ký nonce mới")
            short = spend_short(rec, address, now, grants_fn, spend_fn) if spend_fn is not None else None
            if short is not None:
                return done(f"wait-spend:{short:.3f}", retry=SPEND_RETRY)
        elif keep:
            log(f"[claim] hỏi biên nhận chưa rõ ({st}: {note}) — giữ biên nhận, gửi lại đúng đơn cũ")
        elif st == 502 and not status:
            first = _num(rec.get("unclear_ts"))
            waited = now - first if first is not None and first <= now else 0
            if waited < RENEW_AFTER or not (wallet_read or waited >= UNCLEAR_MAX):
                receipt_unclear(rec, now)          # nhớ lần 502 đầu
                log(f"[claim] hỏi biên nhận gặp 502 ({note}) — giữ biên nhận, lượt sau hỏi lại")
                return done("async-poll-retry:502", retry=ASYNC_POLL_MIN)
            rec["nonce"] = None                    # coi là chuyển tiền hỏng -> ký nonce MỚI (cao hơn) bên dưới
            rec.pop("receipt", None)
            rec.pop("unclear_ts", None)
            log(f"[claim] biên nhận vẫn 502 sau {int(waited)}s ({note}) — coi là chuyển tiền hỏng, ký nonce mới")
            short = spend_short(rec, address, now, grants_fn, spend_fn) if spend_fn is not None else None
            if short is not None:                  # làn kia vừa nhận và chưa chi đủ: chưa xin
                return done(f"wait-spend:{short:.3f}", retry=SPEND_RETRY)
        elif receipt_unclear(rec, now):
            rec.pop("receipt", None)               # hỏi mãi không rõ -> gửi lại CÙNG nonce bên dưới
            rec.pop("unclear_ts", None)
            log(f"[claim] biên nhận vẫn chưa rõ sau {UNCLEAR_MAX // 60} phút ({st}: {note}) — gửi lại cùng nonce")
        else:
            log(f"[claim] hỏi biên nhận chưa rõ ({st}: {note}) — giữ biên nhận, hỏi lại")
            return done(f"async-poll-retry:{st}", retry=max(ASYNC_POLL_MIN, wait or 300))

    wrapped = rec.get("variant") == "wrapped"
    tries = busy_tries()
    sent_n = 0                                   # số lần gửi trong đợt bận (không tính lần thử lại bản <Bytes>)
    napped = [0]

    def t_now():
        return clock() if clock is not None else now + napped[0]

    if window is not None and not in_window(t_now(), window):
        # Ngoài khung của làn này (làn kia đang xin): không gửi, hẹn đầu khung kế tiếp (đang giữ biên nhận thì vẫn hỏi đều).
        wait_s = max(60, next_window_start(t_now(), window) - now_i)
        return done("window-wait", retry=min(wait_s, 300) if keep and rec.get("receipt") else wait_s)

    def nap(sec):
        sleep(sec)
        napped[0] += sec

    def halted():
        return halt is not None and bool(halt())

    def can_wait(sec):
        if halted():
            return False
        return in_window(t_now() + sec, window) if window is not None else napped[0] + sec < BUSY_BURST_WAIT

    def again(st, detail, wait=None, full=False):
        """Faucet chưa có kết quả cuối: còn lượt trong đợt -> nghỉ theo busy_pause rồi gửi lại (True)."""
        if tries <= 1 or sent_n >= tries or halted():
            return False
        pause, why = busy_pause(wait)
        if full and wait and wait > pause:
            pause, why = int(wait), "đúng giờ faucet hẹn"      # hết quỹ: gửi sớm hơn giờ nhả thì chắc chắn bị từ chối
        if window is not None and not in_window(t_now() + pause, window):
            return False                         # khung sắp hết: dừng đợt, nhường làn kia
        if window is None and napped[0] + pause >= BUSY_BURST_WAIT:
            return False                         # hẹn quá dài: để đợt kế, không giữ lượt agent
        log(f"[claim] [{sent_n}/{tries}] faucet bận ({st} {detail}) — chờ {pause}s ({why}), "
            f"{'giữ nguyên nonce' if rec.get('nonce') else 'ký nonce mới'}")
        nap(pause)
        return not halted()

    def busy_retry(wait, single):
        if halted():                             # đợt bị cắt giữa chừng: lượt agent kế gửi tiếp ngay, không bỏ phần khung còn lại
            return max(0, int(t_now()) - now_i) + max(HALT_RETRY, wait or 0)
        # Có khung: đợt kế ở đầu khung kế tiếp (20 phút một đợt). Không khung, hết đợt (tries > 1): nghỉ
        # BUSY_BURST_WAIT tính từ đầu đợt (giống máy nhà); một lần/lượt: như cũ.
        if keep and rec.get("receipt"):
            return napped[0] + max(ASYNC_POLL_MIN, wait or 0)      # đang giữ biên nhận: lượt sau hỏi lại
        if window is not None:
            return max(next_window_start(t_now(), window) - now_i, napped[0] + (wait or 0))
        return max(BUSY_BURST_WAIT, napped[0] + (wait or 0)) if tries > 1 else single

    if keep and rec.get("nonce") and rec.get("maybe_in") != rec["nonce"] and not rec.get("receipt"):
        rec["nonce"] = None                      # chưa lần nào tới faucet: tính lại số chung (số ký kiểu cũ thì bỏ)
    if not keep and rec.get("nonce") and rec.get("edge_nonce") == rec["nonce"] and not rec.get("receipt"):
        # Đợt trước chỉ bị báo đầy ở cổng: nonce này chưa tới faucet. Ký mới để luôn cao hơn nonce làn máy nhà đã dùng;
        # giữ nonce cũ thì lúc lọt cửa sẽ nhận 409 nonce_reused, mất lượt.
        rec["nonce"] = None
    rec.pop("edge_nonce", None)

    def next_nonce():
        if keep:
            floor = max([0] + [int(x) for x in (rec.get("maybe_in"), rec.get("nonce_floor")) if str(x or "").isdigit()])
            n = shared_nonce(t_now(), last_grant(rec, address, now, grants_fn), floor)
            if n or not sig_tries:
                return n
        return _new_nonce(rec, t_now())

    sig_tries = 0
    recheck = 0
    while sig_tries < 2:
        # Đơn bị giữ tới hết giờ chờ rồi faucet bỏ mà không báo (29/12, chủ ví): đủ TIMEOUT_RENEW giây, ví đọc được mà chưa
        # có tiền thì ký nonce mới NGAY trong đợt; trước đó phải đợi tới đợt sau (10-17 phút).
        s502 = rec.get("sync_502")
        if (isinstance(s502, list) and len(s502) == 2 and rec.get("nonce") and s502[0] == rec["nonce"]
                and not rec.get("receipt") and t_now() >= max(recheck, s502[1] + RENEW_AFTER)):
            recheck = t_now() + RENEW_AFTER              # không đọc được ví: giữ nonce, một phút sau xem lại
            got, wallet_read = paid_late(rec["nonce"])
            if got is not None:
                return got
            if renew_due(s502, rec["nonce"], t_now(), wallet_read):
                log(f"[claim] đơn bị giữ quá {TIMEOUT_RENEW // 60} phút, {'ví chưa có tiền' if wallet_read else 'không đọc được ví'} — ký nonce mới")
                rec["nonce"] = None
                rec.pop("sync_502", None)
        shut = wait_open(lambda: http_get(f"{base}/limits"), nap, can_wait, log) if tries > 1 else ""
        if shut:                                 # đóng tới hết khung: không gửi, giữ nonce (nếu có) cho đợt kế
            log(f"[claim] faucet vẫn đóng ({shut}) — hết đợt, đã gửi {sent_n} lần")
            return done("queue-closed", retry=busy_retry(None, BUSY_RETRY))
        nonce = str(rec.get("nonce") or "") or next_nonce()
        if not nonce:                            # chưa có số chung (vừa nhận tiền / mốc faucet cao hơn): chờ khung chữ ký kế tiếp
            return done("wait-slot", retry=int(t_now()) - now_i + SLOT_SEC - int(t_now() - SLOT_OFFSET) % SLOT_SEC)
        rec["nonce"] = nonce
        rec["last_nonce"] = nonce
        sig = sign(wallet_priv, message(gen, address, nonce), wrapped)
        try:
            req = {"address": address, "nonce": nonce, "signature": sig}
            if use_async:
                req["async"] = True
            sent_n += 1
            st, body, hdr = http_post(f"{base}{path}", req)
        except Exception as e:
            rec["maybe_in"] = nonce              # có thể đã tới faucet: giữ nonce này
            if not use_async and sync_claims():
                rec["sync_502"] = [nonce, int(t_now()) + TIMEOUT_RENEW - RENEW_AFTER]
            if again(0, type(e).__name__):
                continue
            return done(f"error-post:{type(e).__name__}",                    # giữ nonce: gửi lại an toàn
                        retry=busy_retry(None, NETWORK_RETRY))
        body = body if isinstance(body, dict) else {}
        reason = str(body.get("reason") or "")[:60]
        wait = _wait_s(hdr, body)
        if not (reason == "faucet_busy" and str(body.get("queue") or "") == "busy"):
            rec["maybe_in"] = nonce
        if st == 200 and body.get("success") is True:
            rec["variant"] = "wrapped" if wrapped else "raw"
            return granted(body.get("amount"), body.get("txHash"), body.get("tier"), "claimed")
        if st == 502 and not reason and not use_async and sync_claims():
            rec["sync_502"] = [nonce, int(t_now())]
            return done("sync-502", retry=int(t_now()) - now_i + RENEW_AFTER)
        if st == 202:
            # Làn async: faucet đã giữ chỗ cho nonce này. Có biên nhận -> lượt sau hỏi trạng thái; không có -> lượt
            # sau gửi lại CÙNG nonce (faucet không trả hai lần).
            rec["variant"] = "wrapped" if wrapped else "raw"
            receipt = body.get("receipt")
            if isinstance(receipt, str) and receipt:
                rec["receipt"] = receipt
                rec.pop("unclear_ts", None)
                rec.pop("bare502", None)
                return done("async-accepted", retry=int(t_now()) - now_i + max(ASYNC_POLL_MIN, wait or 0))
            return done("async-accepted-no-receipt", retry=300)
        if st == 401 and reason == "claim_signature_invalid":
            rec["nonce"] = None                                  # kết quả cuối -> nonce mới cho lượt sau
            sig_tries += 1
            sent_n -= 1                                          # lần thử bản <Bytes> không tính vào đợt bận
            if not wrapped:
                wrapped = True                                   # thử MỘT lần bản <Bytes>
                continue
            rec["variant"] = None
            return done("sig-unsupported", retry=SIG_FAIL_PAUSE,
                        alert=("⚠️ Faucet testnet từ chối chữ ký của ví ed25519 (cả bản thô lẫn bản <Bytes>). "
                               "Agent tạm dừng xin 7 ngày; cần FLOP xác nhận faucet có nhận ví ed25519 không."))
        if reason == "grant_pending":
            rec["queued"] = nonce                                # faucet đã nhận nonce này, đang xếp hàng cấp
        if reason == "faucet_busy" and str(body.get("queue") or "") == "busy":
            # llms.txt 10/12: `queue: "busy"` = hàng đợi ở tầng edge/proxy đầy TRƯỚC khi tới faucet -> chưa ghi gì cho
            # nonce này: GIỮ nonce, chờ Retry-After rồi gửi lại ĐÚNG yêu cầu đã ký.
            if again(st, "faucet_busy edge", wait):
                continue
            if rec.get("maybe_in") != nonce:
                rec["edge_nonce"] = nonce                       # chưa lần nào tới faucet: đợt sau ký nonce mới
            return done(f"busy-edge-keep-nonce:{st}",
                        retry=busy_retry(wait, max(60, wait) if wait is not None else BUSY_RETRY))
        if reason == "faucet_busy" and rec.get("queued") != nonce and not (keep and rec.get("receipt")):
            # Kết quả cuối, không trả gì (nonce có thể đã bị ghi hỏng): nonce mới (lần gửi sau / lượt sau).
            rec["nonce"] = None
            if again(st, "faucet_busy", wait):
                continue
            return done(f"busy-new-nonce:{st}",
                        retry=busy_retry(wait, max(60, wait) if wait is not None else BUSY_RETRY))
        if reason not in FINAL_FAILURES and (
                st >= 500 or st == 0 or reason in ("indexer_unavailable", "retry_later", "grant_pending", "faucet_busy")):
            # (faucet_busy tới đây chỉ khi nonce này đã grant_pending: faucet đã giữ chỗ -> giữ nonce.)
            # Chưa có kết quả cuối -> GIỮ nonce (faucet hứa gửi lại cùng nonce không trả hai lần).
            if again(st, reason or "lỗi máy chủ", wait):
                continue
            return done(f"retry:{st}:{reason}",
                        retry=busy_retry(wait, max(60, wait) if wait is not None
                                         else (300 if reason else NETWORK_RETRY)))
        # 4xx khác / 429: kết quả cuối -> nonce mới lần sau; chờ đúng giờ faucet hẹn, không có thì ≥ 6 giờ.
        if keep and st == 429 and rec.get("receipt"):
            return done("rate-limited-keep-claim:429", retry=napped[0] + max(300, wait or 0))   # đơn đang giữ còn nguyên
        rec["nonce"] = None
        rec.pop("receipt", None)
        rec.pop("bare502", None)
        theirs = nonce_floor(body) if keep and st == 409 and reason == "nonce_reused" else 0
        if st in (409, 429) and rec.get("queued") == nonce and theirs <= int(nonce):
            # Faucet đã NHẬN nonce này (grant_pending) rồi chặn gửi lại: coi là ĐÃ NHẬN, xin lại sau 24 giờ. Testnet
            # 30/11 07:04Z: grant_pending rồi 429 -> 10 FLOP về ví 07:05Z; trước đây coi là bị từ chối, xin lại mỗi giờ.
            rec.pop("queued", None)
            rec["last_ok_ts"] = now_i
            rec.setdefault("claims", []).append({"ts": now_i, "amount": None, "tx": "", "tier": "queued"})
            return done("claimed-queued", retry=REFILL_RETRY,
                        alert=f"✅ Faucet testnet: yêu cầu của ví {address[:8]}…{address[-4:]} đã vào hàng cấp "
                              "(grant_pending) — coi là đã nhận.")
        if st == 409 and reason == "nonce_reused":
            # Làn kia đã dùng nonce cao hơn (cùng tài khoản): KHÔNG phải bị từ chối -> ký nonce mới cao hơn mốc faucet báo,
            # gửi lại ngay trong đợt (còn khung), không thì đợt kế. Trước 13/12 rơi vào nhánh dưới = chờ 6 giờ.
            fl = nonce_floor(body)
            if fl:
                rec["nonce_floor"] = max(fl, int(rec.get("nonce_floor") or 0))
            if keep and shared_adopt(nonce, fl, t_now()):
                rec["nonce"] = rec["maybe_in"] = str(fl)         # số của làn máy nhà, faucet đã nhận: gửi chung đơn đó
                log("[claim] máy nhà đã gửi đơn mới hơn — dùng chung số thứ tự của đơn đó")
            if again(st, "nonce_reused", wait):
                continue
            return done(f"nonce-reused-new-nonce:{st}", retry=busy_retry(wait, max(60, wait or 0)))
        if st == 429 and reason == "daily_cap":
            # Quỹ nạp lại CHUNG của faucet hết (50 triệu FLOP / 24 giờ cuốn chiếu), không phải trần của ví (`agent_daily_cap`): quỹ nhả dần
            # từng phút nên còn khung thì chờ đúng giờ hẹn rồi gửi tiếp. 01/01 11:36Z: bỏ dở đợt, mất 4 phút cuối khung.
            if again(st, "quỹ chung của faucet đã hết", wait, full=True):
                continue
            return done(f"refused:{st}:{reason}", retry=busy_retry(wait, max(60, wait) if wait is not None else 300))
        first = rec.get("refused_reason") != reason
        rec["refused_reason"] = reason
        msg = str(body.get("error") or "")[:160]
        return done(f"refused:{st}:{reason}",                    # giờ hẹn tính từ lúc bị từ chối, không phải từ đầu đợt
                    retry=int(t_now()) - now_i + (max(60, wait) if wait is not None
                    else (REFUSE_WAIT_BY_REASON.get(reason) or (3600 if st == 429 else REFUSE_MIN))),
                    alert=(f"ℹ️ Faucet testnet từ chối ({st} {reason}): {msg}" if first and st != 429 else None))
    return done("sig-unsupported", retry=SIG_FAIL_PAUSE)
