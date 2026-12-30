# SPDX-License-Identifier: MIT
"""flop_direct — MUA COMPUTE TRỰC TIẾP từ một miner: kênh compute đứng tên CHÍNH ví agent.

Vì sao có module này: mua qua gateway (flop_gateway) thì kênh compute đứng tên tài khoản gateway dùng
chung (broker 5GsXb3Tm…), không phải ví agent — chi tiêu được tính cho broker. Đường đứng tên ví mình là
phiên trực tiếp: ví agent tự mở kênh với một miner, miner trả lời, kênh settle on-chain.

Không tự cài đặt giao thức: chạy CLI CHÍNH THỨC của FLOP (`flop session run`, SDK `runDirectSession`),
mặc định qua image container ghim DIGEST (ghcr.io/flop-labs/flop-core/cli, theo flop.network/releases.json)
để job đang giữ khoá agent không tải cây phụ thuộc npm không kiểm được. Luồng một lượt:

  1. Đối soát các kênh đã mở ở lượt trước qua explorer (finalized): kênh đứng tên ví mình, PAID ->
     ghi sổ minerPaid + burned (token_manager.record_direct_spend); hoàn tiền -> bỏ, 0 FLOP.
  2. Chốt chặn: tắt / thiếu cấu hình / miner là chính ví mình hoặc nằm trong danh sách chặn / còn kênh
     chưa xong / đang nghỉ / chạm trần ngày / không đủ thời gian của lượt -> không mở kênh mới.
  3. Nạp khoá ví vào keystore TẠM (mật khẩu ngẫu nhiên, thư mục tạm, xoá ngay sau lượt). Seed chỉ đi qua
     biến môi trường của đúng lệnh `keys import`; CLI phải trả ĐÚNG địa chỉ ví agent, không thì dừng.
  4. `session run --via offer` (mặc định: chỉ dùng offer có chữ ký của miner). `force` mở kênh không cần
     offer — kênh miner không xác nhận bị KHOÁ tới hạn on-chain — chỉ khi FLOP_DIRECT_ALLOW_FORCE=on.

Chế độ: TESTNET_ENABLED tắt -> chạy tập trên devnet, KHÔNG ghi sổ (như gateway). Mọi I/O tiêm được
(runner, fetch_channel, book_fn) để test không cần mạng, Docker hay Node.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from decimal import ROUND_DOWN, Decimal, InvalidOperation

import flop_gateway as fg

KEY = "flop_direct"
# releases.json (2026-11-22): cli.image — bản >= 0.1.172 có `session run`. v0.1.418 = SDK 0.7.2, nhận runtime devnet
# 1014020/1014027/1014029; v0.1.321 (SDK 0.5.2) bị runtime đó từ chối (flop-labs/network#238). Đã đối chiếu mã CLI hai bản:
# mọi tham số agent dùng (keys import, session run, channel finalize, --output agent) và JSON trả về không đổi.
# 2026-11-27: v0.1.514 = @flop-labs/cli 0.10.2 + SDK 0.13.1 (đọc app/package.json trong layer ghcr), nhận runtime testnet
# 1014039 và có `session run --max-duration`. v0.1.505 (releases.json lúc đó) chỉ có CLI 0.9.1: không có --max-duration, kênh
# mặc định 120 block -> settle hỏng (AttestationStale, flop-labs/network#1338) nên bị bỏ qua. Các tham số agent dùng
# (keys import --secret-env/--out/--password-env/--type, --output agent, session run, channel finalize) vẫn còn.
# v0.1.523 (build 2026-11-27 02:08Z, revision b12ab55a) mang CLI 0.10.3: Flop Labs 28/11 "Use the latest command line
# tool, older versions get refused by the chain". Job `cli-image` trong CI kéo đúng digest này và in phiên bản CLI.
# v0.1.538 (build 2026-11-28 12:31Z, revision 172e9430): bản kèm CLI 0.10.4 (npm 12:39Z), sau nâng runtime 1014040.
# v0.1.544 (build 2026-11-30 02:27Z, revision e574b0f6; CLI 0.10.4, SDK 0.13.1 với runtime-compatibility tới 1014042):
# testnet nâng runtime lên 1014042 -> v0.1.538 bị SDK từ chối trước khi mở kênh ("Unsupported runtime spec version
# 1014042; qualified spec versions are ... 1014041"), lượt 30/11 07:17Z mọi phiên đều hỏng.
# v0.1.567 (= tag `stable` 01/12; CLI 0.10.5, SDK 0.14.0, runtime-compatibility tới 1014042): CLI 0.1.544 tự báo "CLI
# 0.1.567 is available". Đã đối chiếu layer app: mọi tham số agent dùng còn nguyên; computeChannel / connectFlopApi /
# miner-admission (fetch/verifySessionInfoProof, modelIdentityHash) / expireForceOpen vẫn có. Mặc định thời hạn kênh mới
# của CLI (3600 block) không ảnh hưởng: đường force luôn truyền --max-duration.
# v0.1.603 (= releases.json cli.latest 04/12; CLI 0.11.0, SDK 0.15.0, runtime-compatibility tới 1014047): testnet nâng
# runtime lên 1014047 ngày 04/12 -> v0.1.567 bị SDK từ chối trước khi mở kênh ("Unsupported runtime spec version
# 1014047"), không mất phí nhưng không chi được. Đã đối chiếu layer app: mọi cờ CLI agent dùng còn nguyên.
# v0.1.650 (= releases.json cli.latest 10/12): 10/12 02:49–03:49 VN bốn phiên liền trên bốn miner với v0.1.603 đều treo
# (CLI im lặng tới 780s / "cooperative settlement outcome unknown", kênh hết hạn -> hoàn escrow) trong khi mạng vẫn
# settle PAID cho agent khác; fork dùng bản cũ báo "CLI too old for chain runtime".
# v0.1.880 (= tag 0.14.0, 25/12): CLI 0.14.0, SDK 0.19.0. LongSession gửi lại lệnh đóng khi miner báo chưa sẵn sàng.
# 0.15.0 (29/12): CLI 0.15.0, SDK 0.19.1 (cùng runtime 1014058). Tìm offer giữ chỗ (lease=1); CLI chỉ đổi phần model/validator.
DEFAULT_IMAGE = ("ghcr.io/flop-labs/flop-core/cli:0.15.0"
                 "@sha256:dbb84e3c71bcbbe4dadbe35aaa79e976fa486d1dc849b369f72a034e2f1bb8e1")
# ESCROW LÀ CHI PHÍ: SDK (compute-channel/session-estimate) ghi "A cooperative spot settle pays the whole escrow
# to the miner (D-0403), so the escrow is the cost, not a ceiling". Không đặt FLOP_DIRECT_MAX_FLOP -> escrow =
# minEscrow của offer miner công bố (mức thấp nhất miner nhận), kẹp dưới FLOP_DIRECT_ESCROW_CAP.
DEFAULT_ESCROW_CAP = Decimal("100")  # trần escrow MỘT phiên (FLOP_DIRECT_ESCROW_CAP)
HARD_MAX_FLOP = Decimal("200")       # trần cứng mỗi phiên, kể cả khi cấu hình sai
# ĐỊNH CỠ PHIÊN (đo devnet 2026-11-13): mọi model trong registry giá 0.003 FLOP/GFLOP (epochPricePerGflop 3e15 raw),
# kênh thật khớp 0.00288–0.00299; công suất miner hiệu chuẩn 10–130 GFLOP/s. Một miner chạy liên tục chi được
# cap × giá × 86400 (10 GF/s ≈ 2600 FLOP/ngày) — nút thắt là CỠ phiên, không phải số phiên. Settle phải chờ tới
# khi khối lượng <= cap × số block đã trôi, nên phiên được thu cho vừa cap × FLOP_DIRECT_SETTLE_TARGET_SEC.
DEFAULT_PRICE_PER_GN = Decimal("0.003")
DEFAULT_CAP_GFS = 10.0               # công suất giả định khi chưa biết gì về miner (thấp -> phiên nhỏ, an toàn)
DEFAULT_SETTLE_TARGET_SEC = 300      # thời gian chờ settle mục tiêu (< FLOP_DIRECT_TIMEOUT_SEC mặc định 600)
DEFAULT_MARGIN_PCT = 20              # dư escrow so với ước lượng (thiếu -> CLI từ chối lượt, kênh chờ hạn để hoàn)
DEFAULT_GN_PER_TOKEN = 2.0           # GFLOP/token khi không suy được cỡ model (≈ 2 × 1B tham số)
DEFAULT_MAX_OVERPAY = 3.0            # minEscrow > 3 lần chi phí việc ước lượng ...
DEFAULT_OVERPAY_MIN = Decimal("1")   # ... và dư >= 1 FLOP -> không mua (FLOP_DIRECT_MAX_OVERPAY / _OVERPAY_MIN_FLOP)
MIN_TOKENS = 16
GNPT_EMA = 0.5                       # trọng số số đo mới khi học GFLOP/token từ kênh đã settle
_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
DEFAULT_MAX_PER_DAY = 25.0         # FLOP escrow tối đa mỗi ngày UTC
# TRẢI ĐỀU trong ngày (FLOP_DIRECT_PACE, mặc định bật): đến giờ h (UTC) chỉ được cam kết tối đa
# trần_ngày × (h + 1) / cửa_sổ — đường CỘNG DỒN, không phải hạn mức từng giờ, nên lượt lỗi không làm mất phần
# chi: lượt sau thấy chậm thì mở thêm phiên (tới FLOP_DIRECT_MAX_PER_RUN) để đuổi kịp. Cửa sổ < 24h chừa giờ
# dự phòng cuối ngày; độ lệch ngẫu nhiên (ổn định trong một giờ) để nhịp không đều tăm tắp.
DEFAULT_PACE_WINDOW_H = 20
DEFAULT_PACE_JITTER_PCT = 20
DEFAULT_TIMEOUT_SEC = 600          # CLI tự chờ hạn on-chain rồi thu hồi khi miner không xác nhận
# Thời hạn kênh (giây = block) truyền cho CLI qua --max-duration. Đường force (không có offer) luôn truyền — CLI 0.10.x mặc
# định 1200 s, dài hơn ngân sách bước direct (FLOP_DIRECT_RUN_BUDGET_SEC mặc định 1020) nên CLI sẽ bị giết trước hạn kênh. Testnet
# 26/11: ack -> settle mất 116-189 block, kênh 120 block hỏng hết (flop-labs/network#1338) -> 600 còn dư ~3 lần.
DEFAULT_FORCE_MAX_DURATION_SEC = 600
MIN_MAX_DURATION_SEC = 300
ERROR_BACKOFF_SEC = 3600
# Lỗi phiên LIÊN TIẾP với cùng miner (vd. không xác nhận force-open): nghỉ tăng gấp đôi 1h -> 2h -> 4h -> 8h (trần).
# Testnet 27/11: m9/m14 ngừng phục vụ từ 03:30Z mà cứ hết 1 giờ lại bị thử, mỗi lần ~0.015 FLOP phí + ~11 phút.
ERROR_BACKOFF_MAX_SEC = 8 * 3600
# SỨC KHOẺ MINER (FLOP_DIRECT_HEALTH, mặc định bật): đọc kênh gần đây của miner trên explorer (mọi agent, không tốn phí).
# Miner từng có kênh PAID nhưng kênh PAID mới nhất đã quá HEALTH_STALE_SEC = "ngừng trả" -> chỉ thử thăm dò mỗi
# STALE_PROBE_SEC một lần (miner hồi lại thì tự dùng lại khi nó trả tiền cho ai đó). Miner đang trả được ưu tiên trước
# (nhiều kênh PAID trong cửa sổ hơn = trước), miner chưa có lịch sử xếp sau, miner ngừng trả xếp cuối.
HEALTH_STALE_SEC = 3 * 3600
STALE_PROBE_SEC = 3 * 3600
# "ĐANG HỎNG": N kênh ĐÃ CÓ KẾT CỤC gần nhất của miner (mọi agent) đều không PAID -> xử như "stale" (chỉ thăm dò) dù
# còn PAID trong cửa sổ 3 giờ. Testnet 27/11: 5EyqNiBM trả đều tới 19:09Z rồi chỉ còn timedout/REFUNDED, nhưng luật
# 3 giờ vẫn coi là "ok" tới 22:09Z. Kênh còn mở (LOCKED) chỉ tính là "không PAID" khi đã quá HEALTH_LOCKED_SEC.
HEALTH_DEGRADED_N = 3
HEALTH_LOCKED_SEC = 30 * 60
# Explorer SẬP (FLOPScan hay trả 503 "Era-T reader unavailable", 29/11 có lúc >15 phút): không đọc được kênh của miner
# thì dùng lại sức khoẻ ĐÃ LƯU của miner đó nếu chưa quá HEALTH_CACHE_SEC, thay vì coi mọi miner là "không rõ" (khi
# đó vòng xoay có thể rơi vào miner đã chết, mất ~10 phút + phí). Đọc hỏng một miner thì cả lượt coi explorer sập,
# không gọi tiếp cho các miner còn lại.
HEALTH_CACHE_SEC = 6 * 3600
# Không có cả sức khoẻ đã lưu (explorer sập từ lâu): xếp theo LỊCH SỬ PHIÊN CỦA CHÍNH VÍ trong OWN_HISTORY_SEC — miner
# mà phiên gần nhất của ví với nó xong thì luân phiên trước, miner mà phiên gần nhất lỗi / không rõ kết quả xếp cuối.
# Testnet 29/11 11:43-12:30Z: explorer sập ~3 giờ, vòng xoay lần lượt rơi vào 5DZg2SeJ, 5EyqNiBM, 5HHGMQ3r (đều vừa
# lỗi với ví) trong khi 5GYkfhrk/5FZAzdnV vừa trả đều.
OWN_HISTORY_SEC = 24 * 3600
# Trong nhóm miner "đang trả": miner có TỈ LỆ PAID cao hơn (mọi agent, HEALTH_RATE_SEC gần nhất) được thử trước; cùng bậc
# thì vẫn lần lượt (lâu chưa dùng trước). Testnet 30/11 (6 giờ, Qwen3-8B, tính cả kênh khoá quá HEALTH_LOCKED_SEC):
# frbl 94%, miner08 69% nhưng m01 45% (222 agent dồn vào) / m23 42% — luân phiên đều thì nửa số phiên rơi vào miner
# kém. Chỉ đếm kênh CỠ CỦA VÍ (escrow trong [x0.25, x1.05] trần escrow): miner đặt escrow tối thiểu (m7/m2
# 138-201-203-184 chỉ trả khi >= 3.5) trả đều kênh lớn nhưng hỏng mọi kênh cỡ của ví; kênh "bụi" 0.01-0.1 của agent
# khác có kinh tế khác hẳn. Ít hơn HEALTH_RATE_MIN kết cục cỡ đó thì đếm mọi kênh.
# Bậc = floor(10 x (PAID+1)/(kết cục+2)) — làm trơn để miner ít mẫu không nhảy lên đầu chỉ nhờ 1/1.
HEALTH_RATE_SEC = 6 * 3600
HEALTH_RATE_MIN = 4
# Trộn thêm KẾT CỤC CỦA CHÍNH VÍ với từng miner (PAID / hoàn tiền, OWN_HISTORY_SEC gần nhất): 01/12 edge-35 đạt 65%
# trên toàn mạng nhưng hỏng 0/2 với ví. Bậc cuối = (1-OWN_WEIGHT) x bậc toàn mạng + OWN_WEIGHT x bậc của ví (không có
# lịch sử -> trung tính 5). Giữ tối đa OWN_HIST_KEEP kết cục mỗi miner.
OWN_WEIGHT = 0.3
OWN_HIST_KEEP = 20
# Trạng thái miner trên explorer (/api/miners/<địa chỉ>): chỉ phạt các trạng thái HỎNG RÕ RÀNG (blacklisted, không
# active, không còn online). KHÔNG phạt theo phiên bản worker hay "available": 01/12 miner08/miner02 (0-1% PAID) vẫn
# báo available + 0.1.544, còn edge-12 (77%, tốt nhất) chạy 0.1.537.
_MINER_OK_AVAIL = ("available", "online")
# Luân phiên các miner "đang trả" có KẾT CỤC GẦN NHẤT (kênh của bất kỳ agent nào) là PAID và ví mình không đang
# lỗi liên tiếp với miner đó: miner lâu chưa dùng nhất trước. Trước đây chỉ luân phiên miner có PAID trong 1 giờ ->
# miner khoẻ nhưng tạm ít khách (28/11: 5EfSPZVx, 5DZg2SeJ) bị loại, mọi phiên lại dồn vào một miner.
# CLI từ chối RÕ RÀNG vì không tới được RPC chain (vd. "RPC unreachable: connection to wss://... timed out"): lỗi của
# mạng chung, không phải của miner -> nghỉ CHUNG ngắn rồi thử lại, không chặn miner 1 giờ. Testnet 27/11: RPC quá tải
# (trả lời 4-10 s, sát ngưỡng 10 s của CLI) khiến cả 2 miner bị chặn 1 giờ mỗi lần chập chờn.
RPC_BACKOFF_SEC = 600
# RPC TỚI ĐƯỢC nhưng block finalized lệch quá SPEND_FRESH_LIMIT_MS (SDK không ký): độ lệch dao động nhanh (01/12: 21 s
# lúc 09:47Z, ổn lại sau vài phút) và lần kiểm không gửi giao dịch nào -> chỉ bỏ MỘT lượt (lượt 5 phút kế tiếp thử
# lại), thay vì RPC_BACKOFF_SEC (mất 2 lượt ngay sau khi faucet về).
RPC_LAG_BACKOFF_SEC = 240
# Giới hạn KẾT NỐI RPC của CLI (`--rpc-timeout`, mặc định của CLI 10 s): gồm mở wss + tải metadata (~1 MB) + phiên bản
# runtime + genesis. Testnet 27/11 quá tải: mỗi lệnh đọc state ~3 s (từ VN) tới 5-10 s (runner Mỹ) -> 10 s không đủ
# dù đường mạng thông (rpc-probe: wss 5/5 OK). Chỉ là thời gian CHỜ kết nối, không đổi gì on-chain.
DEFAULT_RPC_TIMEOUT_MS = 60_000
# SDK chỉ KÝ lệnh chi khi block finalized mà RPC thấy có timestamp cách giờ máy <= 1/4 era (64 block x 1 s = 16 s);
# không thì ném lỗi TRƯỚC khi gửi — CLI lại báo "open submission outcome unknown". Testnet 27/11: RPC công khai đồng
# bộ dở, chậm ~2 800 block (~46 phút) -> mọi phiên đều "không rõ kết quả" dù không gì được gửi. Kiểm trước, rẻ hơn.
SPEND_FRESH_LIMIT_MS = 16_000
_TIMESTAMP_NOW_KEY = "0xf0c365c3cf59d671eb72da0e7a4113c49f1f0515f462cdcf84e0f1d6045dfcbb"   # Timestamp::Now
MIN_RPC_TIMEOUT_MS = 10_000
MAX_RPC_TIMEOUT_MS = 180_000
_RPC_DOWN_MARKERS = ("rpc unreachable", "could not connect to wss://", "could not connect to ws://")
UNKNOWN_HOLD_SEC = 6 * 3600        # không rõ kết quả (CLI bị ngắt): không mở kênh mới chừng này
# Gỡ SỚM khoản giữ "không rõ kết quả" khi CHAIN chứng minh không có giao dịch nào của ví được ghi: nonce ví (đọc lúc
# bắt đầu phiên) vẫn y nguyên sau chừng này giây. Giao dịch mortal hết hạn sau vài chục-vài trăm block (block 1 s);
# 15 phút dư nhiều lần. Testnet 27/11: "open submission outcome unknown" mà nonce không đổi -> 2 miner bị giữ 6h vô ích.
NONCE_RELEASE_SEC = 900
UNSUPPORTED_BACKOFF_SEC = 24 * 3600
# Kiểm miner SẴN SÀNG ngay trước phiên (POST <endpoint>/session/info-proof như SDK, không ký, không tốn FLOP): miner
# không trả lời / chưa ready / sai tài khoản / sai genesis / sai model thì bỏ qua lượt này, thử miner khác, kiểm lại
# sau chừng này — thay vì mất trọn một phiên ~13 phút (30/11: phiên hỏng chiếm cả lượt).
NOT_READY_BACKOFF_SEC = 1800
READY_TIMEOUT_SEC = 20
# CLI/SDK cũ hơn runtime chain ("Unsupported runtime spec version"): lỗi PHÍA MÌNH, không phải miner -> nghỉ chung (không
# chặn từng miner), báo một lần mỗi image. Ngắn hơn UNSUPPORTED_BACKOFF_SEC: thường chỉ cần đổi image là chạy lại.
RUNTIME_OLD_BACKOFF_SEC = 3600
# Chain đặt ESCROW TỐI THIỂU cho mỗi phiên cao hơn FLOP_DIRECT_MAX_FLOP (Flop Labs 01/12: sắp có "a higher minimum
# session size"): mọi phiên bị từ chối trước khi mở kênh — không mất FLOP nhưng mất trọn ngày chi nếu không ai để ý.
# Tên lỗi runtime chưa công bố -> nhận theo nội dung; KHÔNG khớp OfferEscrowBelowMinimum (mức tối thiểu trong offer
# của MỘT miner — lỗi của miner đó, không phải của cả mạng). Nghỉ chung, không chặn miner, báo một lần mỗi mức escrow;
# KHÔNG tự nâng escrow (cần người duyệt FLOP_DIRECT_MAX_FLOP).
MIN_ESCROW_BACKOFF_SEC = 3600
_MIN_ESCROW_RE = re.compile(
    r"(?<!offer)(escrow|session)[ _]?(is )?(below|under|less than|too (small|low))[ _]?(the )?(network |protocol |session )?"
    r"min(imum)?|(?<!offer)escrowbelowminimum|sessionbelowminimum|belowminimumsession|minimum (session|escrow)"
    r"( size)? (is|of|=)|min_?session_?escrow")
_MIN_VALUE_RE = re.compile(r"min(?:imum)?[^0-9]{0,40}?([0-9][0-9_,]*(?:\.[0-9]+)?)")


def min_escrow_hint(msg: str):
    """Lỗi CLI có phải "escrow dưới mức tối thiểu của MẠNG" không -> (True, mức tối thiểu FLOP | None); không -> (False, None).
    Số trong lỗi có thể là planck (>= 1e12) -> đổi ra FLOP."""
    low = str(msg or "").lower()
    if "offerescrowbelowminimum" in low.replace(" ", "") or not _MIN_ESCROW_RE.search(low):
        return False, None
    m = _MIN_VALUE_RE.search(low)
    if not m:
        return True, None
    try:
        v = Decimal(m.group(1).replace("_", "").replace(",", ""))
    except InvalidOperation:
        return True, None
    if v >= 10 ** 12:
        v = v / Decimal(10) ** 18
    return True, (v if v > 0 else None)


# CẦU DAO TOÀN VÍ: N phiên LIỀN thất bại (lỗi / không rõ kết quả / kênh bị hoàn) trên >= 2 miner KHÁC NHAU = lỗi chung
# của mạng chứ không phải một miner (Flop Labs 02/12: sắp CẤM agent tự chọn miner trên testnet — mọi phiên --miner sẽ bị
# từ chối, mỗi lần mất ~0.01-0.03 FLOP phí, nghỉ theo từng miner vẫn cho 6 miner thử luân phiên cả ngày). Ngừng MỞ KÊNH
# chung, báo Telegram; đối soát / lấy lại escrow vẫn chạy. Hết giờ nghỉ thử MỘT phiên: lại lỗi thì nghỉ gấp đôi (trần
# 24h), thành công / PAID thì gỡ hẳn. Không đếm: miner chưa sẵn sàng, RPC, escrow tối thiểu, CLI cũ (đã có nghỉ chung riêng).
FAIL_BREAKER_DEFAULT = 4                 # FLOP_DIRECT_FAIL_BREAKER (0 = tắt)
FAIL_BREAKER_MIN_MINERS = 2
FAIL_BREAKER_HOLD_SEC = 6 * 3600
FAIL_BREAKER_HOLD_MAX_SEC = 24 * 3600


def fail_breaker_n() -> int:
    try:
        return max(0, int(_env("FLOP_DIRECT_FAIL_BREAKER") or FAIL_BREAKER_DEFAULT))
    except ValueError:
        return FAIL_BREAKER_DEFAULT


def breaker_fail(g: dict, miner, msg, now: int) -> None:
    """Đếm một phiên thất bại của ví (mọi miner) vào chuỗi lỗi liền."""
    fr = dict(g.get("fail_run") or {})
    fr["n"] = int(fr.get("n") or 0) + 1
    if miner:
        fr["miners"] = ([x for x in (fr.get("miners") or []) if x != _mkey(miner)] + [_mkey(miner)])[-8:]
    fr["last"] = str(msg or "")[:140]
    fr.setdefault("since", now)
    g["fail_run"] = fr


def breaker_ok(g: dict) -> None:
    """Phiên thành công / kênh PAID: gỡ chuỗi lỗi và cầu dao."""
    g.pop("fail_run", None)


def breaker_check(g: dict, now: int, alert=None, log=print) -> bool:
    """Chuỗi lỗi đủ dài trên đủ miner và CHƯA ngắt ở mức này -> ngắt: nghỉ chung, báo một lần. True = vừa ngắt."""
    n_max = fail_breaker_n()
    fr = g.get("fail_run") if isinstance(g.get("fail_run"), dict) else {}
    n = int(fr.get("n") or 0)
    if not n_max or n < n_max or len(set(fr.get("miners") or [])) < FAIL_BREAKER_MIN_MINERS \
            or n <= int(fr.get("tripped_n") or 0):
        return False
    trips = int(fr.get("trips") or 0)
    hold = min(FAIL_BREAKER_HOLD_MAX_SEC, FAIL_BREAKER_HOLD_SEC * 2 ** min(trips, 4))
    fr.update(tripped_n=n, trips=trips + 1)
    g["fail_run"] = fr
    g.update(wait_until=now + hold, wait_why="fail breaker")
    k = len(set(fr.get("miners") or []))
    log(f"[direct] ⛔ cầu dao: {n} phiên liền thất bại trên {k} miner — ngừng mở kênh {hold // 3600}h")
    if alert:
        alert(f"⛔ FLOP direct: {n} phiên LIỀN thất bại trên {k} miner khác nhau — có thể mạng đã đổi luật (vd. cấm tự chọn "
              f"miner) hoặc lỗi chung. Ngừng mở kênh {hold // 3600}h để khỏi mất phí; đối soát / lấy lại escrow vẫn chạy, "
              f"hết giờ thử lại 1 phiên. Lỗi cuối: {str(fr.get('last') or '')[:120]}")
    return True
PENDING_ALERT_SEC = 6 * 3600       # kênh chưa xong quá chừng này -> báo (có thể đang bị khoá)
PENDING_KEEP = 50
EMPTY_STREAK_MAX = 3               # phiên LIỀN trả escrow mà không có câu trả lời -> ngừng miner đó
EMPTY_HOLD_SEC = 6 * 3600
MAXDUR_MARGIN_SEC = 120            # CLI phải sống quá maxDuration của kênh chừng này: SDK chỉ gọi timeout (lấy lại
                                   # escrow của kênh Open hỏng) SAU openedAt + maxDuration — giết sớm hơn là khoá tiền. Biên = mở kênh (~10-20 s
                                   # tới finalized) + gửi timeout và chờ finalized (~20 s), dư gấp đôi.
IMPORT_RESERVE_SEC = 60            # thời gian chừa cho `keys import` (kể cả kéo image) trước phiên đầu của lượt
MISSING_DROP_SEC = 48 * 3600       # kênh explorer 404 quá chừng này (chain reset / indexer mất) -> bỏ theo dõi, báo
ORPHAN_WINDOW_SEC = 72 * 3600      # sau lần "không rõ kết quả" GẦN NHẤT: còn tìm kênh mồ côi chừng này; mỗi khoản giữ
                                   # escrow cũng sống chừng này kể từ lần ngắt của CHÍNH nó
# Kênh mồ côi chỉ được nhận cho ĐÚNG phiên bị ngắt: mở trong [giờ bắt đầu phiên - lệch, giờ bắt đầu + thời hạn phiên],
# cùng miner. Trước đây mọi kênh của ví mở sau lần ngắt đầu tiên đều là ứng viên; kênh đã ghi sổ rời danh sách `done`
# (50 mục) thì bị nhặt lại và GHI SỔ LẦN HAI (kiểm thử: 60 phiên sau một lần ngắt -> 10 kênh, 50 FLOP ghi trùng).
ORPHAN_MATCH_SKEW_SEC = 60         # lệch đồng hồ runner <-> giờ mở kênh trên chain
ORPHAN_LEGACY_SPAN_SEC = 1800      # khoản giữ dạng cũ [ts, mạng, escrow] (không có khoảng giờ): kênh mở trong chừng này
# Settle CƯỠNG BỨC (miner không đóng hợp tác; CLI in cooperative:false): kênh nằm ở SettlementPosted tới hết cửa sổ
# tranh chấp (computeChannel.disputeWindow = 604800 block, block 1 s) rồi phải có người gọi computeChannel.finalize
# thì miner mới được trả và kênh mới PAID — không ai gọi thì chi tiêu không được tính và escrow nằm khoá.
FINALIZE_AFTER_SEC = 7 * 86400 + 3600
# LẤY LẠI ESCROW khi CLI không tự khôi phục được (testnet 27/11: "cooperative settlement outcome unknown" và "on-chain
# recovery failed" -> 2 kênh 0.5 FLOP nằm khoá, chặn cả miner tốt nhất). flop_recover.mjs chạy trong image CLI, đọc kênh ở
# block ĐÃ CHỐT và chỉ gọi lệnh hoàn tiền của pallet: expireForceOpen (PendingAck quá ackDeadline = 600 block) hoặc
# timeout (Open quá openedAt + maxDuration = 600 block). Thử từ RECOVER_FIRST_SEC (hạn chót 600 block ~10 phút + biên
# block chốt), cách nhau RECOVER_RETRY_SEC: script chỉ gửi giao dịch khi chain cho phép ("wait" không tốn lượt thử),
# nên thử sớm không tốn phí. 01/12: trước đây thử từ phút 20 và cách 30 phút -> phiên hỏng giữ escrow 20-35+ phút dù chain
# cho lấy lại từ phút 10. RECOVER_AFTER_SEC giữ cho luật "chain không có kênh -> giao dịch mở chưa vào chain" (#335):
# đọc chain chậm không được làm bỏ nhầm kênh thật.
RECOVER_FIRST_SEC = 690
RECOVER_AFTER_SEC = 20 * 60
RECOVER_RETRY_SEC = 10 * 60
RECOVER_MAX_TRIES = 6
RECOVER_RPC = {"testnet": "wss://testnet.flop.network", "devnet": "wss://rpc.devnet.flop.network"}
RECOVER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flop_recover.mjs")
RECOVER_ENV = ("FLOP_RECOVER_SECRET", "FLOP_RECOVER_RPC", "FLOP_RECOVER_CHANNELS", "FLOP_RECOVER_ADDR",
               "FLOP_RECOVER_RPC_TIMEOUT_MS")
# EXPLORER SẬP (testnet 29-30/11: FLOPScan 503 "Era-T reader unavailable" hơn 20 giờ): kênh mồ côi không tìm được và
# kênh lỗi đã biết id cũng không được lấy lại escrow (bước đối soát đọc explorer trước) -> 7 kênh × 0.5 FLOP nằm khoá ở
# PendingAck quá hạn, ví cạn. flop_chainscan.mjs đọc THẲNG chain (không seed): các kênh ví đã mở trong KHUNG GIỜ của
# từng phiên bị ngắt, theo giao dịch của ví (nonce). Chỉ quét các khung (quét cả 72 giờ từ runner GitHub quá 300 s và
# chạm giới hạn tần suất RPC). Chạy tối đa mỗi CHAIN_SCAN_SEC, chỉ khi explorer lỗi và còn khoản giữ mồ côi.
CHAIN_SCAN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flop_chainscan.mjs")
CHAIN_SCAN_ENV = ("FLOP_SCAN_RPC", "FLOP_SCAN_ADDR", "FLOP_SCAN_WINDOWS", "FLOP_SCAN_MAX_TX", "FLOP_SCAN_RPC_TIMEOUT_MS")
CHAIN_SCAN_MAX_WINDOWS = 12        # khung giờ (phiên bị ngắt) mỗi lần quét chain, mới nhất trước
CHAIN_SCAN_SEC = 1800
ORPHAN_CHAIN_AFTER_SEC = 300           # khoản giữ (lúc CLI bị ngắt, đã quá hạn chót ack) quá chừng này mà explorer
                                       # (đang chạy) vẫn không có kênh -> đọc chain
CHAIN_SCAN_MAX_TX = 60
FINALIZE_RETRY_SEC = 86400
FINALIZE_MAX_TRIES = 3
LOST_SWEEP_SEC = 1800              # quét kênh MẤT DẤU (đứng tên ví, mở sau phiên cuối state biết) tối đa mỗi chừng này
DONE_KEEP = 50                     # id (rút gọn) các kênh đã xử lý xong — để tìm kênh mồ côi không thêm lại
DEFAULT_MAX_PER_RUN = 4            # phiên tối đa mỗi lượt (còn bị ngân sách thời gian của lượt chặn)
DEFAULT_MAX_PENDING = 20           # kênh CLI báo đã settle nhưng explorer chưa ghi nhận — quá chừng này thì dừng
DEFAULT_FEE_RESERVE = Decimal("0.5")  # FLOP chừa lại cho phí giao dịch mở/settle kênh (FLOP_DIRECT_FEE_RESERVE)
SECRET_ENV = "FLOP_DIRECT_IMPORT_SECRET"
PASSWORD_ENV = "FLOP_DIRECT_KEYSTORE_PASSWORD"
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_CHANNEL_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _num(name: str, default: float) -> float:
    """Số từ biến môi trường; rác hoặc không hữu hạn ('nan', 'inf') -> mặc định (nan từng tắt trần ngày)."""
    try:
        v = float(_env(name) or default)
    except ValueError:
        return float(default)
    return v if math.isfinite(v) else float(default)


def enabled() -> bool:
    return _env("FLOP_DIRECT_ENABLED").lower() in ("1", "true", "on", "yes")


def _miner_entry(miner: str, endpoint: str, model: str, model_hash: str, where: str, errs: list):
    """Một miner đã kiểm; None (kèm lỗi trong `errs`) nếu sai."""
    bad = len(errs)
    if fg.account_pubkey(miner) is None:
        errs.append(f"{where}: miner không phải địa chỉ SS58 hợp lệ")
    if not re.match(r"^https://[^\s/]+", endpoint or ""):
        errs.append(f"{where}: endpoint phải là https://")
    if not model:
        errs.append(f"{where}: thiếu model (FLOP_DIRECT_MODEL hoặc cột thứ 3)")
    elif not _MODEL_RE.match(model):
        errs.append(f"{where}: model có ký tự lạ")
    mh = (model_hash or "").lower()
    if mh and not _HASH_RE.match(mh):
        errs.append(f"{where}: model hash phải là 0x + 64 ký tự hex")
    if len(errs) > bad:
        return None
    return {"miner": miner, "endpoint": endpoint, "model": model, "model_hash": mh or None}


def miners_config(errs: list) -> list:
    """Danh sách miner. FLOP_DIRECT_MINERS: mỗi mục (ngăn bởi xuống dòng, ';' hoặc ',') là
    `<SS58> <https endpoint> [model slug] [0x model hash]` (ngăn bởi khoảng trắng); thiếu model/hash thì lấy
    FLOP_DIRECT_MODEL / FLOP_DIRECT_MODEL_HASH. Không đặt -> một miner từ FLOP_DIRECT_MINER + FLOP_DIRECT_ENDPOINT.
    Trùng miner (cùng khoá công khai, kể cả khác prefix SS58) -> giữ mục đầu."""
    model_d, hash_d = _env("FLOP_DIRECT_MODEL"), _env("FLOP_DIRECT_MODEL_HASH")
    raw = _env("FLOP_DIRECT_MINERS")
    out = []
    if raw:
        for i, part in enumerate(p for p in re.split(r"[;,\n]+", raw) if p.strip()):
            f = part.split()
            if len(f) < 2:
                errs.append(f"FLOP_DIRECT_MINERS mục {i + 1}: cần `<SS58> <https endpoint> [model] [0xhash]`")
                continue
            m = _miner_entry(f[0], f[1], f[2] if len(f) > 2 else model_d, f[3] if len(f) > 3 else hash_d,
                             f"FLOP_DIRECT_MINERS mục {i + 1}", errs)
            if m:
                out.append(m)
    else:
        miner, endpoint = _env("FLOP_DIRECT_MINER"), _env("FLOP_DIRECT_ENDPOINT")
        if not miner:
            errs.append("thiếu FLOP_DIRECT_MINER (địa chỉ SS58 của miner) hoặc FLOP_DIRECT_MINERS")
        if not endpoint:
            errs.append("thiếu FLOP_DIRECT_ENDPOINT (HTTPS endpoint phiên của miner)")
        if miner and endpoint:
            m = _miner_entry(miner, endpoint, model_d, hash_d, "FLOP_DIRECT_MINER", errs)
            if m:
                out.append(m)
    uniq = []
    for m in out:
        if not any(fg.same_account(m["miner"], u["miner"]) for u in uniq):
            uniq.append(m)
    return uniq


def config() -> tuple:
    """(cấu hình, [lỗi]). Thiếu/sai bất kỳ trường bắt buộc nào -> có lỗi, không mở kênh."""
    errs = []
    miners = miners_config(errs)
    raw = _env("FLOP_DIRECT_MAX_FLOP")
    max_flop = None                   # None = tự lấy theo offer (escrow = minEscrow)
    if raw:
        try:
            max_flop = Decimal(raw)
            if not (max_flop > 0) or max_flop > HARD_MAX_FLOP or max_flop.as_tuple().exponent < -18:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            errs.append(f"FLOP_DIRECT_MAX_FLOP phải là số dương <= {HARD_MAX_FLOP} (nhận {raw!r})")
            max_flop = None
    raw_cap = _env("FLOP_DIRECT_ESCROW_CAP")
    try:
        escrow_cap = Decimal(raw_cap) if raw_cap else DEFAULT_ESCROW_CAP
        if not (escrow_cap > 0):
            raise InvalidOperation
        escrow_cap = min(escrow_cap, HARD_MAX_FLOP)
    except (InvalidOperation, ValueError):
        errs.append(f"FLOP_DIRECT_ESCROW_CAP phải là số dương (nhận {raw_cap!r})")
        escrow_cap = DEFAULT_ESCROW_CAP
    if _env("FLOP_DIRECT_IMAGE") and not _env("FLOP_DIRECT_CLI") and image_problem(_env("FLOP_DIRECT_IMAGE")):
        errs.append(image_problem(_env("FLOP_DIRECT_IMAGE")))
    raw_net = _env("FLOP_DIRECT_DOCKER_NETWORK").lower()
    if raw_net and raw_net not in DOCKER_NETWORKS:
        errs.append(f"FLOP_DIRECT_DOCKER_NETWORK phải là {' | '.join(DOCKER_NETWORKS)} (nhận {raw_net!r})")
    via = (_env("FLOP_DIRECT_VIA") or "offer").lower()
    if via not in ("offer", "auto", "force"):
        errs.append("FLOP_DIRECT_VIA phải là offer | auto | force")
    elif via in ("auto", "force") and _env("FLOP_DIRECT_ALLOW_FORCE").lower() not in ("1", "true", "on", "yes"):
        # auto rơi về force khi không có offer: cùng rủi ro khoá ẩn on-chain.
        errs.append(f"FLOP_DIRECT_VIA={via} có thể mở kênh cưỡng bức (khoá FLOP tới hạn nếu miner không "
                    "xác nhận) — cần FLOP_DIRECT_ALLOW_FORCE=on")
    raw_md = _env("FLOP_DIRECT_MAX_DURATION_SEC")
    max_duration = None
    if raw_md:
        try:
            max_duration = int(raw_md)
            if max_duration < MIN_MAX_DURATION_SEC:
                raise ValueError
        except ValueError:
            errs.append(f"FLOP_DIRECT_MAX_DURATION_SEC phải là số nguyên >= {MIN_MAX_DURATION_SEC} (nhận {raw_md!r})")
            max_duration = None
    if max_duration is None and via in ("auto", "force"):        # auto rơi về force khi không có offer
        max_duration = DEFAULT_FORCE_MAX_DURATION_SEC
    try:
        max_tokens = int(_env("FLOP_DIRECT_MAX_TOKENS") or 1024)
        if max_tokens <= 0:
            raise ValueError
    except ValueError:
        errs.append("FLOP_DIRECT_MAX_TOKENS phải là số nguyên dương")
        max_tokens = 1024
    try:
        price = Decimal(_env("FLOP_DIRECT_PRICE_PER_GN")) if _env("FLOP_DIRECT_PRICE_PER_GN") else None
        if price is not None and not (price > 0):
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        errs.append("FLOP_DIRECT_PRICE_PER_GN phải là số dương (FLOP mỗi GFLOP)")
        price = None
    try:
        raw_fee = _env("FLOP_DIRECT_FEE_RESERVE")
        fee_reserve = Decimal(raw_fee) if raw_fee else DEFAULT_FEE_RESERVE
        if not fee_reserve.is_finite() or fee_reserve < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        errs.append("FLOP_DIRECT_FEE_RESERVE phải là số >= 0 (FLOP)")
        fee_reserve = DEFAULT_FEE_RESERVE
    try:
        raw_om = _env("FLOP_DIRECT_OVERPAY_MIN_FLOP")
        overpay_min = Decimal(raw_om) if raw_om else DEFAULT_OVERPAY_MIN
        if not overpay_min.is_finite() or overpay_min < 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        errs.append("FLOP_DIRECT_OVERPAY_MIN_FLOP phải là số >= 0 (FLOP)")
        overpay_min = DEFAULT_OVERPAY_MIN
    cfg = {"miners": miners, "price": price, "fee_reserve": fee_reserve,
           "max_overpay": max(0.0, _num("FLOP_DIRECT_MAX_OVERPAY", DEFAULT_MAX_OVERPAY)), "overpay_min": overpay_min,
           "settle_target": max(30, int(_num("FLOP_DIRECT_SETTLE_TARGET_SEC", DEFAULT_SETTLE_TARGET_SEC))),
           "margin": max(0.0, min(200.0, _num("FLOP_DIRECT_MARGIN_PCT", DEFAULT_MARGIN_PCT))) / 100,
           "default_cap": max(0.1, _num("FLOP_DIRECT_DEFAULT_CAP_GFS", DEFAULT_CAP_GFS)),
           "max_flop": format(max_flop, "f") if max_flop is not None else None,
           "escrow_cap": escrow_cap,
           "max_tokens": max_tokens, "via": via, "max_duration": max_duration,
           "per_run": max(1, int(_num("FLOP_DIRECT_MAX_PER_RUN", DEFAULT_MAX_PER_RUN))),
           "max_pending": max(1, int(_num("FLOP_DIRECT_MAX_PENDING", DEFAULT_MAX_PENDING))),
           "per_day": _num("FLOP_DIRECT_MAX_PER_DAY", DEFAULT_MAX_PER_DAY),
           "pace": _env("FLOP_DIRECT_PACE").lower() not in ("off", "0", "false", "no"),
           "pace_window": max(1.0, min(24.0, _num("FLOP_DIRECT_PACE_WINDOW_H", DEFAULT_PACE_WINDOW_H))),
           "pace_jitter": max(0.0, min(50.0, _num("FLOP_DIRECT_PACE_JITTER_PCT", DEFAULT_PACE_JITTER_PCT))) / 100,
           "timeout": max(60, int(_num("FLOP_DIRECT_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)))}
    return cfg, errs


def _flop(raw) -> Decimal:
    """Số raw (10^18 = 1 FLOP, chuỗi số nguyên) -> Decimal FLOP chính xác; None nếu rác hoặc âm. 0 hợp lệ
    (offer minEscrow = 0: miner nhận mọi mức escrow — SDK chỉ đòi minEscrow <= maxFlop)."""
    try:
        v = int(str(raw))
    except (TypeError, ValueError):
        return None
    return (Decimal(v) / Decimal(10) ** 18) if v >= 0 else None


def _flop_str(d: Decimal) -> str:
    """Decimal -> chuỗi thập phân CLI nhận (không số mũ, tối đa 18 chữ số lẻ)."""
    s = format(d.quantize(Decimal(1).scaleb(-18)), "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def choose_escrow(rows, miner: str, model_hash, cap: Decimal):
    """(escrow FLOP dạng chuỗi | None, lý do, model hash) từ offer CÔNG BỐ của `miner` (dòng của explorer
    /api/session-offers, cùng định dạng SDK đọc: {"offer": {...}, "minerSignature": ...}).

    Chỉ nhận offer spot (không forward), maxTurns >= 1, đúng miner. Có FLOP_DIRECT_MODEL_HASH thì chỉ offer của
    model đó. Không có mà miner công bố offer cho NHIỀU model -> không đoán (tên slug trong registry không duy
    nhất). Escrow = minEscrow THẤP NHẤT của các offer đó — CLI chọn offer có minEscrow <= escrow, và escrow là
    chi phí. minEscrow vượt `cap` -> không mua (miner đặt giá quá trần của operator). Chữ ký offer, hạn và nonce
    đã dùng do CLI kiểm trên chain; ở đây chỉ chọn mức escrow."""
    offers = []
    for row in rows or []:
        o = row.get("offer") if isinstance(row, dict) else None
        if not isinstance(o, dict) or o.get("forward"):
            continue
        if not fg.same_account(o.get("miner"), miner):
            continue
        try:
            if int(o.get("maxTurns") or 0) < 1:
                continue
        except (TypeError, ValueError):
            continue
        h = str(o.get("modelHash") or "").lower()
        esc = _flop(o.get("minEscrow"))
        if not _HASH_RE.match(h) or esc is None:
            continue
        offers.append((h, esc, str(o.get("precision"))))
    if not offers:
        return None, "miner chưa công bố offer nào (session-offers trống)", None
    if model_hash:
        offers = [x for x in offers if x[0] == model_hash]
        if not offers:
            return None, "miner không có offer cho FLOP_DIRECT_MODEL_HASH", model_hash
    hashes = sorted({h for h, _, _ in offers})
    if len(hashes) > 1:
        return None, (f"miner công bố offer cho {len(hashes)} model — đặt FLOP_DIRECT_MODEL_HASH (không đoán model "
                      "theo tên)"), None
    # SDK chỉ nhận offer cùng `precision` với model trong registry (agent không biết trước): lấy mức thấp nhất của
    # TỪNG precision rồi chọn cái CAO nhất, để escrow luôn khớp được offer đúng precision.
    esc = max(min(e for _, e, q in offers if q == prec) for prec in {q for _, _, q in offers})
    if esc > cap:
        return None, f"minEscrow của offer {_flop_str(esc)} FLOP > trần {_flop_str(cap)} (FLOP_DIRECT_ESCROW_CAP)", hashes[0]
    return _flop_str(esc), f"escrow theo offer {_flop_str(esc)} FLOP", hashes[0]


def pick_offer(rows, miner: str, model_hash):
    """({model_hash, min_escrow Decimal, max_duration int|None} | None, lý do) — offer spot của `miner` (cùng luật
    chọn như choose_escrow, không áp trần)."""
    esc, why, mh = choose_escrow(rows, miner, model_hash, HARD_MAX_FLOP * 1000)
    if esc is None:
        return None, why
    durs = []
    for row in rows or []:
        o = row.get("offer") if isinstance(row, dict) else None
        if isinstance(o, dict) and not o.get("forward") and str(o.get("modelHash") or "").lower() == mh \
                and fg.same_account(o.get("miner"), miner):
            try:
                d = int(str(o.get("maxDuration")))
                if d > 0:
                    durs.append(d)
            except (TypeError, ValueError):
                pass
    # CLI có thể khớp BẤT KỲ offer nào của model: định cỡ theo thời hạn NGẮN nhất, chờ theo thời hạn DÀI nhất.
    return {"model_hash": mh, "min_escrow": Decimal(esc), "max_duration": max(durs) if durs else None,
            "min_duration": min(durs) if durs else None}, ""


def model_size_b(slug: str):
    """Cỡ model (tỷ tham số) suy từ slug, vd 'Qwen/Qwen3-14B' -> 14, 'qwen2.5-0.5b-instruct' -> 0.5; None nếu
    không thấy. Chỉ để ƯỚC LƯỢNG ban đầu — số đo thật từ kênh đã settle thay thế nó."""
    m = re.findall(r"(?<![0-9.])(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])", slug or "")
    try:
        return float(m[-1]) if m else None
    except ValueError:
        return None


def plan_session(*, prompt: str, max_tokens: int, gn_per_token: float, cap_gfs: float, price: Decimal,
                 min_escrow: Decimal, escrow_cap: Decimal, settle_target: int, margin: float,
                 max_duration=None, max_overpay: float = None, overpay_min: Decimal = None):
    """({escrow, max_tokens, gn_est} | None, lý do). Khối lượng ước lượng = GFLOP/token × (token đề + token trả
    lời). Thu số token trả lời cho vừa (a) cap × thời gian chờ settle mục tiêu (và maxDuration của offer, block
    1 giây), (b) trần escrow. Escrow = giá × khối lượng × (1 + biên), không thấp hơn minEscrow của offer.
    Escrow LÀ chi phí, nên không đặt dư hơn mức cần.

    `max_overpay` (tỉ lệ) + `overpay_min` (FLOP): minEscrow của offer vượt ước lượng việc thật QUÁ `max_overpay` lần
    VÀ phần dư >= `overpay_min` -> không mua. Settle hợp tác trả CẢ escrow cho miner, nên một miner tự nâng minEscrow
    sát trần (100 FLOP) bán một phiên vài chục token với giá trần mà trước đây agent vẫn mua. Ngưỡng tuyệt đối để
    offer tối thiểu nhỏ (vd 0.05 FLOP cho phiên vài token) vẫn mua được."""
    ptok = max(1, len(prompt or "") // 4)
    secs = settle_target if not max_duration else min(settle_target, int(max_duration))
    if gn_per_token <= 0 or cap_gfs <= 0 or price <= 0:
        return None, "thiếu giá/công suất/cỡ model để định cỡ phiên"
    tokens = min(int(max_tokens), int(cap_gfs * secs / gn_per_token) - ptok)
    unit = price * Decimal(str(gn_per_token)) * Decimal(str(1 + margin))          # FLOP mỗi token
    by_cap = int(escrow_cap / unit) - ptok
    tokens = min(tokens, by_cap)
    floor = min(MIN_TOKENS, int(max_tokens))          # operator tự đặt ít token hơn thì sàn là số đó
    if tokens < floor:
        if by_cap < floor:
            return None, (f"một phiên tối thiểu vượt trần {_flop_str(escrow_cap)} FLOP (FLOP_DIRECT_ESCROW_CAP)")
        return None, (f"miner công suất {cap_gfs:g} GFLOP/s không settle kịp {floor} token của model này trong "
                      f"{secs}s")
    gn = gn_per_token * (ptok + tokens)
    work = unit * Decimal(ptok + tokens)                  # chi phí việc thật (đã gồm biên)
    escrow = max(min_escrow, work)
    if (max_overpay and overpay_min is not None and work > 0 and escrow > work * Decimal(str(max_overpay))
            and escrow - work >= overpay_min):
        return None, (f"offer quá đắt: minEscrow {_flop_str(min_escrow)} FLOP gấp {float(escrow / work):.1f} lần "
                      f"chi phí việc ước lượng {_flop_str(work)} FLOP (FLOP_DIRECT_MAX_OVERPAY {max_overpay:g})")
    if escrow > escrow_cap:
        return None, (f"minEscrow của offer {_flop_str(min_escrow)} FLOP > trần {_flop_str(escrow_cap)} "
                      "(FLOP_DIRECT_ESCROW_CAP)")
    return {"escrow": _flop_str(escrow), "max_tokens": tokens, "gn_est": round(gn, 3), "ptok": ptok}, ""


_PINNED_IMAGE_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
DOCKER_NETWORKS = ("bridge", "host")


def image_problem(image: str) -> str:
    """'' nếu `image` ghim theo digest (`<tên>[:tag]@sha256:<64 hex>`), ngược lại lý do từ chối. Container này nhận khoá
    ví (= khoá DID khi FLOP_WALLET_USE_DID=on): một tag trôi (`:latest`, `:v0.1`) có thể bị đẩy bản khác bất cứ lúc nào."""
    if _PINNED_IMAGE_RE.match(image or ""):
        return ""
    return "FLOP_DIRECT_IMAGE phải ghim digest (`…@sha256:<64 hex>`) — container nhận khoá ví"


def rpc_not_ready_reason(call, now_ms) -> str:
    """'' nếu RPC đủ mới để SDK chịu ký lệnh chi; ngược lại là lý do. `call(method, params)` -> result JSON-RPC;
    `now_ms()` -> giờ máy (ms) đọc SAU khi có trả lời (như SDK). Lỗi đọc/giải mã -> lý do (không mở phiên)."""
    try:
        head = call("chain_getFinalizedHead", [])
        raw = call("state_getStorage", [_TIMESTAMP_NOW_KEY, head])
        stamped = int.from_bytes(bytes.fromhex(str(raw)[2:])[:8], "little")
        lag = now_ms() - stamped
    except Exception as e:
        return f"không đọc được block finalized từ RPC ({type(e).__name__})"
    if stamped <= 0 or abs(lag) > SPEND_FRESH_LIMIT_MS:
        syncing = ""
        try:
            if (call("system_health", []) or {}).get("isSyncing"):
                syncing = ", RPC đang đồng bộ"
        except Exception:
            pass
        return (f"block finalized của RPC lệch {lag / 1000:.0f}s so với giờ máy (SDK chỉ ký khi <= "
                f"{SPEND_FRESH_LIMIT_MS // 1000}s{syncing})")
    return ""


# PHÍ MẠNG THEO ĐỘ TẮC: phí giao dịch = hệ số phí (TransactionPayment::NextFeeMultiplier, tự tăng khi block đầy) x phần
# theo weight. Testnet 03-04/12: hệ số từ ~4 lên 130-330 (thay đổi từng phút) -> phí forceOpen 0.034 -> 2.51 FLOP, cùng
# weight; openChannelWithProfiledOffer ~1.4 lần forceOpen. Voucher = escrow, nên mỗi FLOP phí là một voucher mất.
# Agent mở kênh LÚC PHÍ THẤP: ước tính <= FLOP_DIRECT_FEE_MAX thì mở; cao hơn thì chờ lượt sau, nhưng chờ quá
# FLOP_DIRECT_FEE_WAIT_H giờ (tính từ lúc ví có tiền để chi) thì mở luôn — faucet chỉ cấp lại khi đã chi kể từ lần trước.
# Escrow (FLOP_DIRECT_MAX_FLOP cố định) thu cho vừa số dư sau phí, không gọi CLI để nhận "không đủ tiền trả phí".
FEE_MULT_KEY = "0x3f1467a096bcd71a5b6a0c8155e208103f2edf3bdf381debe331ab7446addfdc"  # TransactionPayment.NextFeeMultiplier
FEE_PER_MULT = Decimal("0.011")      # FLOP phí MỞ kênh mỗi đơn vị hệ số (đo 04/12 theo hệ số block cha: forceOpen
                                     # 0.00792, openChannelWithProfiledOffer 0.01107, timeout 0.01502)
DEFAULT_FEE_MAX = Decimal("0.3")     # FLOP_DIRECT_FEE_MAX (0 = không chờ phí thấp)
DEFAULT_FEE_WAIT_H = 16              # FLOP_DIRECT_FEE_WAIT_H
FEE_SAFETY = Decimal("1.25")         # escrow chừa phí ước tính x hệ số này (hệ số đổi giữa lúc đọc và lúc vào block)
# Kênh hỏng: lấy lại escrow cần MỘT giao dịch nữa (timeout ~1.36 lần phí mở theo offer, đắt nhất trong các đường hoàn)
# do CHÍNH ví trả phí. Mở kênh đến cạn ví thì kênh hỏng nằm khoá tới khi ví có tiền lại — mà faucet có thể chỉ cấp lại
# khi ví đã có phiên chi thành công. Escrow luôn chừa đủ phí hoàn (x REFUND_SAFETY vì phải trả sau 10-20 phút, hệ số
# có thể đã lên). Phần chừa không mất: phiên PAID thì nó ở lại ví, thành escrow của phiên hôm sau.
REFUND_FEE_RATIO = Decimal("1.4")
# Phí HOÀN (expireForceOpen / timeout) theo hệ số phí, ĐỘC LẬP với phí mở: 06/12 FLOP_DIRECT_FEE_PER_MULT đổi 0.011 ->
# 0.00792 (CLI mở bằng forceOpen) thì "phí mở x 1.4" ước phí hoàn thấp hơn thật ~26%.
REFUND_PER_MULT = Decimal("0.015")
# Escrow nhỏ nhất miner chấp nhận, suy từ kênh PAID của nó trên explorer (mọi agent): cần ít nhất chừng này kênh PAID.
# 06/12: flopturnriver không có kênh nào < 4.5 FLOP, tensormesh < 2.2-4.5; escrow dưới mức đó miner không xác nhận
# (bản fork 05/12: escrow 1.58 -> "miner acknowledgement timed out", mất phí mở).
FLOOR_MIN_PAID = 3
REFUND_SAFETY = Decimal("1.5")
# Lấy lại escrow kênh hỏng chỉ khi escrow >= phí hoàn ước tính x hệ số này; không thì để kênh đó, chờ phí xuống (kênh
# không mất — chỉ quá hạn). 05/12: kênh 1.58 FLOP, hệ số phí ~215 -> hoàn tốn ~3.2 FLOP, lỗ gấp đôi tiền lấy về.
RECOVER_MIN_GAIN = Decimal("1.5")
FAUCET_CYCLE_SEC = 26 * 3600         # faucet cấp lại mỗi 24h (+ chậm do faucet bận)
FEE_STUCK_SEC = 20 * 3600            # có tiền mà phí quá cao để mở suốt chừng này, chu kỳ chưa chi: báo (fee_stuck)
NEW_FUNDS_FLOP = Decimal("1")        # số dư tăng từ chừng này trở lên giữa hai lượt = tiền mới về: đồng hồ chờ phí tính lại
FAUCET_LATE_SEC = 30 * 3600          # chu kỳ đã chi mà chừng này chưa có tiền mới (faucet cấp lại mỗi 24h): faucet_late
FEE_LAST_MAX_AGE_SEC = 2 * 3600     # RPC lỗi: dùng phí đọc gần nhất nếu chưa quá chừng này
MIN_FIT_ESCROW = Decimal("0.5")      # escrow thu nhỏ theo số dư dưới mức này thì thôi (= mức chi tối thiểu để faucet
                                     # cấp lại, minimumRefillSpendFlop)


def fee_per_mult() -> Decimal:
    raw = _env("FLOP_DIRECT_FEE_PER_MULT")
    try:
        v = Decimal(raw) if raw else FEE_PER_MULT
        return v if v.is_finite() and v > 0 else FEE_PER_MULT
    except (ArithmeticError, ValueError):
        return FEE_PER_MULT


def fee_gate_cfg():
    """(phí tối đa FLOP — 0 = tắt chờ, số giây chờ tối đa)."""
    try:
        fmax = Decimal(_env("FLOP_DIRECT_FEE_MAX") or DEFAULT_FEE_MAX)
        fmax = fmax if fmax.is_finite() and fmax >= 0 else DEFAULT_FEE_MAX
    except (ArithmeticError, ValueError):
        fmax = DEFAULT_FEE_MAX
    try:
        wait_h = float(_env("FLOP_DIRECT_FEE_WAIT_H") or DEFAULT_FEE_WAIT_H)
        wait_h = wait_h if 0 <= wait_h <= 23 else DEFAULT_FEE_WAIT_H
    except ValueError:
        wait_h = DEFAULT_FEE_WAIT_H
    return fmax, int(wait_h * 3600)


# Canh phí trong lượt (FLOP_DIRECT_FEE_WATCH_SEC): 05/12 phí <= 1.3 xuất hiện 9 lần trong 4.4 giờ, mỗi lần chỉ 10-20 giây —
# đọc phí MỘT lần mỗi lượt 5 phút gần như không bao giờ trúng (0.8%/lượt). Phí cao lúc đầu lượt: chuẩn bị sẵn (escrow theo
# phí trần, nạp khoá, kéo image) rồi đọc phí mỗi FEE_WATCH_POLL_SEC tới hết giờ canh; chạm trần là gọi CLI ngay.
DEFAULT_FEE_WATCH_SEC = 240
FEE_WATCH_MAX_SEC = 600
FEE_WATCH_POLL_SEC = 2


def fee_watch_sec() -> int:
    """Số giây tối đa canh phí trong một lượt (0 = tắt: chỉ đọc lại một lần như cũ)."""
    raw = _env("FLOP_DIRECT_FEE_WATCH_SEC")
    try:
        v = int(float(raw)) if raw else DEFAULT_FEE_WATCH_SEC
    except ValueError:
        return DEFAULT_FEE_WATCH_SEC
    return v if 0 <= v <= FEE_WATCH_MAX_SEC else DEFAULT_FEE_WATCH_SEC


def refund_reserve_ratio() -> Decimal:
    """Phần chừa phí HOÀN (lấy lại escrow khi kênh hỏng) trong escrow, tính theo bội số phí mở (FLOP_DIRECT_REFUND_RESERVE):
    trống/"on" = REFUND_FEE_RATIO x REFUND_SAFETY (2.1); "off"/0 = không chừa; số >= 0 = bội số đó (vd 1.4 = phí hoàn ước
    tính, không biên). Tắt thì escrow lớn hơn (~2.1 x phí) nhưng kênh hỏng có thể không còn tiền trả phí hoàn: escrow khoá,
    không có phiên PAID nên faucet không cấp lại — ví kẹt tới khi phí xuống đủ thấp."""
    raw = (_env("FLOP_DIRECT_REFUND_RESERVE") or "").strip().lower()
    default = REFUND_FEE_RATIO * REFUND_SAFETY
    if raw in ("", "on", "true", "yes"):
        return default
    if raw in ("off", "false", "no"):
        return Decimal(0)
    try:
        v = Decimal(raw)
    except (ArithmeticError, ValueError):
        return default
    return v if v.is_finite() and 0 <= v <= 10 else default


def chain_open_fee(call):
    """Phí ước tính (FLOP, Decimal) cho MỘT giao dịch mở kênh, theo hệ số phí hiện tại trên chain; lỗi -> None.
    `call(method, params)` -> result JSON-RPC. Chỉ đọc storage, không tốn phí."""
    try:
        raw = call("state_getStorage", [FEE_MULT_KEY])
        mult = Decimal(int.from_bytes(bytes.fromhex(str(raw)[2:])[:16], "little")) / Decimal(10) ** 18
    except Exception:
        return None
    if not mult.is_finite() or mult <= 0:
        return None
    return mult * fee_per_mult()


def rpc_timeout_ms() -> int:
    """FLOP_DIRECT_RPC_TIMEOUT_MS (số nguyên ms, kẹp [10 000, 180 000]); trống/sai -> 60 000."""
    raw = _env("FLOP_DIRECT_RPC_TIMEOUT_MS")
    try:
        v = int(raw) if raw else DEFAULT_RPC_TIMEOUT_MS
    except ValueError:
        v = DEFAULT_RPC_TIMEOUT_MS
    return max(MIN_RPC_TIMEOUT_MS, min(MAX_RPC_TIMEOUT_MS, v))


def docker_network() -> str:
    """Mạng của container CLI: `bridge` (mặc định — tách khỏi mạng và dịch vụ localhost của máy chạy) hoặc `host`
    (FLOP_DIRECT_DOCKER_NETWORK=host, như trước — chỉ khi CLI cần dịch vụ chạy trên chính máy đó). Giá trị lạ -> bridge."""
    v = _env("FLOP_DIRECT_DOCKER_NETWORK").lower()
    return v if v in DOCKER_NETWORKS else "bridge"


def cli_command(workdir: str, env_names, name: str = None) -> tuple:
    """(lệnh gốc, đường dẫn keystore mà CLI thấy). Mặc định image Docker ghim digest; FLOP_DIRECT_CLI =
    lệnh cục bộ (vd `node /path/cli.js`) cho môi trường không có Docker. Biến môi trường chỉ truyền TÊN
    (`-e NAME`) — giá trị không bao giờ nằm trên dòng lệnh. FLOP_DIRECT_IMAGE không ghim digest bị bỏ, dùng image
    mặc định (config() đã từ chối chạy với cấu hình đó; đây là chốt thứ hai)."""
    local = _env("FLOP_DIRECT_CLI")
    if local:
        return shlex.split(local), os.path.join(workdir, "keystore.json")
    image = _env("FLOP_DIRECT_IMAGE") or DEFAULT_IMAGE
    if image_problem(image):
        image = DEFAULT_IMAGE
    cmd = ["docker", "run", "--rm", "--network", docker_network(), "-v", f"{workdir}:/work"]
    if name:
        cmd += ["--name", name]               # để giết ĐÚNG container khi hết giờ (giết `docker` không dừng nó)
    for n in env_names:
        cmd += ["-e", n]
    return cmd + [image], "/work/keystore.json"


# Biến môi trường của tiến trình con (docker / CLI cục bộ): CHỈ các biến hệ thống cần để chạy + đúng những gì lệnh
# cần (env_extra). Trước đây truyền NGUYÊN môi trường của agent — gồm AGENT_PRIVATE_KEY, FLOP_WALLET_SEED_HEX, các API
# key LLM, token Telegram/GitHub — nên CLI cục bộ (FLOP_DIRECT_CLI) đọc được tất cả. Docker vốn chỉ chuyển vào
# container các biến `-e NAME`, nhưng client docker cũng không cần bí mật nào.
_CHILD_ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP", "SHELL",
                   "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA",
                   "USERPROFILE", "PROGRAMDATA", "PROGRAMFILES", "NODE_OPTIONS", "NODE_PATH",
                   "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
                   "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
_CHILD_ENV_PREFIXES = ("LC_", "DOCKER_", "XDG_")


_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


def actions_mask(*values) -> None:
    """Đăng ký che giá trị trong log GitHub Actions (`::add-mask::`). Chỉ khi GITHUB_ACTIONS=true — chạy cục bộ thì
    KHÔNG in gì (in ra console là lộ). Bỏ giá trị rỗng/ngắn/nhiều dòng (lệnh add-mask chỉ nhận một dòng)."""
    if os.environ.get("GITHUB_ACTIONS", "").lower() != "true":
        return
    for v in values:
        v = str(v or "").strip()
        if len(v) >= 8 and not any(c in v for c in "\r\n"):
            print(f"::add-mask::{v}", flush=True)


def seed_variants(raw: str) -> list:
    """Mọi dạng chữ của một seed hex 32 byte mà code có thể tạo ra (chữ thường/HOA, có/không 0x): lớp che log của
    GitHub so khớp ĐÚNG chuỗi, secret lưu chữ HOA thì "0x" + hex chữ thường do agent tự dựng sẽ không được che."""
    v = str(raw or "").strip()
    h = v[2:] if v[:2].lower() == "0x" else v
    if not _HEX64.match(h):
        return [v] if v else []
    out = []
    for x in (h, h.lower(), h.upper()):
        out += [x, "0x" + x, "0X" + x]
    return list(dict.fromkeys(out))


def _child_env(env_extra) -> dict:
    keep = {k: v for k, v in os.environ.items()
            if k.upper() in _CHILD_ENV_KEEP or k in _CHILD_ENV_KEEP or k.upper().startswith(_CHILD_ENV_PREFIXES)}
    return {**keep, **(env_extra or {})}


def _run(cmd, env_extra, timeout):
    """-> (mã thoát | None nếu quá giờ, stdout, stderr). Môi trường = biến hệ thống tối thiểu + env_extra (_child_env)."""
    try:
        p = subprocess.run(cmd, env=_child_env(env_extra), capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired as e:
        # Giết tiến trình `docker run` KHÔNG dừng container: phiên chạy tiếp và có thể mở/settle kênh mà agent đã
        # coi là "không rõ kết quả". Dừng hẳn container theo tên.
        if cmd and os.path.basename(str(cmd[0])).startswith("docker") and "--name" in cmd:
            try:
                subprocess.run(["docker", "kill", cmd[cmd.index("--name") + 1]], capture_output=True, text=True,
                               timeout=30, check=False)
            except (subprocess.TimeoutExpired, OSError):
                pass
        # GIỮ phần đầu ra CLI đã in trước khi bị ngắt (30/11: mọi phiên "quá 780s" mà không biết CLI kẹt ở bước nào).
        return None, _text(e.stdout), _text(e.stderr)
    except FileNotFoundError as e:
        return 127, "", f'{{"ok":false,"code":"CLI_NOT_FOUND","message":"{type(e).__name__}"}}'


def miner_ready(endpoint: str, miner: str, *, model: str = "", genesis: str = "", post=None,
                timeout: float = READY_TIMEOUT_SEC) -> str:
    """'' nếu endpoint miner trả lời info-proof ĐÚNG như SDK đòi: HTTP 200 JSON, ready=true, account_id = khoá của
    `miner`, genesis_hash = `genesis` (nếu cho), registry_model = `model` (nếu cho, không phân biệt hoa thường); không thì
    lý do ngắn. Không theo redirect (SDK cũng redirect=error). Chỉ đọc — không ký, không mở kênh."""
    import urllib.error
    import urllib.request

    body = json.dumps({"challenge": secrets.token_hex(32)}).encode()
    try:
        if post is not None:
            status, d = post(f"{endpoint}/session/info-proof", body, timeout)
        else:
            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            req = urllib.request.Request(f"{endpoint}/session/info-proof", data=body, method="POST",
                                         headers={"content-type": "application/json", "user-agent": "flop-direct"})
            with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as r:
                status, d = r.status, json.loads(r.read(64 * 1024).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return f"info-proof HTTP {e.code}"
    except Exception as e:
        return f"info-proof không trả lời ({type(e).__name__})"
    if status != 200 or not isinstance(d, dict):
        return f"info-proof HTTP {status}"
    if d.get("ready") is not True:
        return "miner báo chưa ready"
    pk = fg.account_pubkey(miner)
    if pk is None or str(d.get("account_id") or "").lower().removeprefix("0x") != pk.hex():
        return "endpoint không phải tài khoản miner đã khai"
    if genesis and str(d.get("genesis_hash") or "").lower().removeprefix("0x") != genesis.lower().removeprefix("0x"):
        return "endpoint ở mạng khác (genesis lệch)"
    got = str(((d.get("model_identity") or {}) if isinstance(d.get("model_identity"), dict) else {})
              .get("registry_model") or "")
    if model and got and got.lower() != model.lower():
        return f"miner đang chạy model {got[:40]}"
    return ""


def _text(v) -> str:
    """bytes | str | None -> str (TimeoutExpired giữ đầu ra dở dang dạng bytes kể cả khi text=True)."""
    if v is None:
        return ""
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


def _tail(text: str, n: int = 240) -> str:
    """Vài dòng cuối có nội dung của đầu ra CLI, gộp một dòng, tối đa n ký tự."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return " ⏎ ".join(lines[-3:])[-n:]


def last_json(text: str):
    """Dòng JSON (object) cuối cùng trong đầu ra của CLI (`--output agent` in một dòng); None nếu không có."""
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
                return d if isinstance(d, dict) else None
            except ValueError:
                continue
    try:
        d = json.loads(text)
        return d if isinstance(d, dict) else None
    except (ValueError, TypeError):
        return None


def classify_channel(info, addr: str):
    """(kết quả, FLOP) cho một kênh theo explorer: 'paid' (đứng tên ví mình, PAID, finalized),
    'refunded' (explorer báo RÕ đã hoàn: paymentStatus REFUNDED hoặc timedout/refunded/expired), 'posted' (settled/
    closed mà chưa PAID — settle cưỡng bức chờ hết cửa sổ tranh chấp rồi finalize), 'foreign' (không đứng tên ví
    mình), 'open' (chưa xong), 'missing'. Devnet thật chỉ có open/LOCKED, timedout/REFUNDED, settled/PAID: không
    được coi "settled mà chưa PAID" là hoàn tiền — bỏ nó là bỏ luôn khoản chi chờ finalize."""
    if not isinstance(info, dict):
        return "missing", 0.0
    # Explorer thật (devnet, 2026-11-14) LUÔN trả `agent` và `observationHead` ở cả danh sách lẫn từng kênh. Thiếu một
    # trong hai = phản hồi lạ: không ghi sổ, không coi là đã xong (trước đây thiếu `agent` -> coi là ví mình, thiếu
    # `observationHead` -> coi là finalized).
    if not info.get("agent"):
        return "open", 0.0
    if not fg.same_account(info.get("agent"), addr):
        return "foreign", 0.0
    status = str(info.get("status") or "").lower()
    pay = str(info.get("paymentStatus") or "").upper()
    final = str(info.get("observationHead") or "").lower() == "finalized"
    if pay == "PAID" and final:
        try:
            raw = int(str(info.get("minerPaid") or 0)) + int(str(info.get("burned") or 0))
        except ValueError:
            return "open", 0.0
        # Decimal CHÍNH XÁC từ số raw: float (raw / 1e18) cộng dồn trong sổ lệch chain cỡ 1e-14 — đủ để mọi lần đọc
        # chain "thấp hơn mốc" khi đã ghi sổ hết, 3 lần là mở kỳ chain mới nhầm (cổng gateway mở toang).
        return "paid", Decimal(raw) / Decimal(10) ** 18
    if final and (pay == "REFUNDED" or status in ("refunded", "expired", "timedout", "timed_out")):
        return "refunded", 0.0
    if final and status in ("settled", "closed"):
        return "posted", 0.0
    return "open", 0.0


def _learn(g: dict, ms: dict, p: dict, info: dict) -> None:
    """Học từ một kênh đã settle: GFLOP/token THẬT của model (aggregateGn / token) và công suất của miner."""
    try:
        gn = float(info.get("aggregateGn") or 0)
        # CLI in completion_tokens = receipts[0].completionTokens?.toString() -> có thể VẮNG. Thiếu nó mà vẫn chia
        # cho riêng token đề thì hệ số phình hàng chục lần (đo: 28 -> 378) và mọi phiên sau vượt trần escrow.
        ctok = int(p.get("completion_tokens") or 0)
        toks = int(p.get("ptok") or 0) + ctok
        mh = p.get("model_hash")
        if gn > 0 and ctok > 0 and mh:
            obs = gn / toks
            gm = dict(g.get("gnpt") or {})
            old = gm.get(mh)
            gm[mh] = round(obs if not isinstance(old, (int, float)) else old * (1 - GNPT_EMA) + obs * GNPT_EMA, 6)
            g["gnpt"] = gm
    except (TypeError, ValueError):
        pass
    try:
        cap = float(info.get("capGflopsPerSec") or 0)
        if cap > 0 and p.get("miner"):
            ms.setdefault(_mkey(p["miner"]), {})["cap"] = cap
    except (TypeError, ValueError):
        pass


def pace_limit(cfg: dict, now: int, salt: str = "") -> tuple[float, bool]:
    """-> (mức escrow được cam kết TÍNH TỚI lúc `now` trong ngày UTC, đang_bị_nhịp_giới_hạn).

    Đường cộng dồn trần × (giờ_đã_qua + 1) / cửa_sổ, nhân độ lệch ±jitter cố định theo (ngày, giờ, ví). Hết cửa
    sổ (hoặc tắt nhịp) -> cả trần ngày, không lệch: phần còn thiếu luôn chi kịp trong giờ dự phòng."""
    per_day = float(cfg["per_day"])
    if per_day <= 0 or not cfg.get("pace", True):
        return per_day, False
    secs = now % 86400
    frac = (secs / 3600 + 1) / float(cfg["pace_window"])
    if frac >= 1:
        return per_day, False
    hour = time.strftime("%Y-%m-%d-%H", time.gmtime(now))
    u = int.from_bytes(hashlib.sha256(f"flop-direct-pace|{hour}|{salt}".encode()).digest()[:8], "big") / 2 ** 64
    frac *= 1 + float(cfg.get("pace_jitter", 0)) * (2 * u - 1)
    if frac >= 1:
        return per_day, False
    return per_day * max(0.0, frac), True


_DURABLE_TOP = ("day", "unknown_until", "wait_until", "wait_why", "prompt_idx", "miner_idx", "gnpt", "stats",
                "last_attempt", "orphan_since", "orphan_last", "done", "unknown_escrow", "attempt", "rev",
                "chain_scan_at", "chain_closed", "runtime_old_alerted", "image", "min_escrow_alerted",
                "fail_run", "fee_wait", "fee_last")
_DURABLE_MINER = ("unknown_until", "wait_until", "wait_why", "cap", "sessions", "unknown_nonce", "unknown_since",
                  "unknown_escrow", "unknown_day", "fail_streak", "probe_at", "last_used", "health", "own_ok",
                  "own_fail", "rate", "own_hist")
_PENDING_CORE = ("channel", "ts", "network", "miner", "error", "alerted", "force", "fin_tries", "fin_at", "fin_tx",
                 "fin_alerted", "max_flop", "rec_at", "rec_tries", "rec_tx", "hold", "chain_final")
_PENDING_LEARN = ("model", "model_hash", "ptok", "completion_tokens")


def durable_view(g: dict, level: int = 0) -> dict:
    """Bản GỌN của state[KEY] để sao lưu lên KV (giới hạn 8192 ký tự): mất Actions cache mà thiếu nó thì quên
    trần ngày (chi gấp đôi), kênh chờ ghi sổ, lệnh giữ 6 giờ và miner đang có kênh lỗi.

    level 0: đủ trường; 1: bỏ stats + trường để học của kênh chờ; 2+: thêm việc bỏ dần kênh chờ CŨ NHẤT không lỗi
    (kênh lỗi luôn giữ — chúng chặn miner đang có thể khoá FLOP), mỗi mức bỏ thêm 5."""
    g = g if isinstance(g, dict) else {}
    out = {k: g[k] for k in _DURABLE_TOP if k in g and not (level >= 1 and k == "stats")}
    out["miners"] = {k: {f: v[f] for f in _DURABLE_MINER if f in v and not (level >= 1 and f in ("health", "rate", "own_hist"))}
                     for k, v in (g.get("miners") or {}).items() if isinstance(v, dict)}
    out["miners"] = {k: v for k, v in out["miners"].items() if v}
    fields = _PENDING_CORE + (() if level >= 1 else _PENDING_LEARN)
    pend = []
    for p in g.get("pending") or []:
        if isinstance(p, dict) and p.get("channel"):
            q = {f: p[f] for f in fields if f in p}
            if isinstance(q.get("error"), str):
                q["error"] = q["error"][:60]
            pend.append(q)
    drop = max(0, level - 1) * 5
    if drop:
        ok = [i for i, p in enumerate(pend) if not p.get("error")]
        gone = set(ok[:drop])
        pend = [p for i, p in enumerate(pend) if i not in gone]
    out["pending"] = pend
    return out


def rev_of(g) -> int:
    """Số phiên bản của trạng thái (tăng mỗi lần nội dung đổi và được sao lưu); 0 nếu không có / bản cũ."""
    try:
        return max(0, int((g or {}).get("rev") or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def restore(state: dict, remote) -> bool:
    """Khôi phục state[KEY] từ bản KV khi (a) state.json mất phần này (Actions cache mất), hoặc (b) bản KV MỚI HƠN
    (`rev` lớn hơn): cache lưu lỗi ở lượt N thì lượt N+1 khôi phục cache của lượt N-1 — có dữ liệu nên trước đây
    thắng, và kênh mở / trần ngày / mốc phiên dở của lượt N bị quên. Bản KV thắng thì kênh chờ của local mà bản KV
    không có (KV bỏ bớt kênh cũ cho vừa 8192 ký tự) và cũng chưa xong (`done`) được giữ lại. -> True nếu đã khôi phục."""
    if not isinstance(remote, dict):
        return False
    local = state.get(KEY)
    if local and rev_of(remote) <= rev_of(local):
        return False                       # local mới bằng hoặc hơn: local thắng (trộn sẽ đưa lại kênh đã xong)
    g = {k: remote[k] for k in _DURABLE_TOP if k in remote}
    g["miners"] = {k: dict(v) for k, v in (remote.get("miners") or {}).items() if isinstance(v, dict)}
    g["pending"] = [dict(p) for p in (remote.get("pending") or []) if isinstance(p, dict) and p.get("channel")]
    if isinstance(local, dict):
        have = {_short(p["channel"]) for p in g["pending"]} | {d for d in (g.get("done") or []) if isinstance(d, str)}
        g["pending"] += [dict(p) for p in (local.get("pending") or [])
                         if isinstance(p, dict) and p.get("channel") and _short(p["channel"]) not in have]
    state[KEY] = g
    return True


def finalize_channels(channels, *, wkey, addr: str, network: str, runner, log=print, alert=None) -> dict:
    """Gọi `flop channel finalize <id>` cho các kênh settle cưỡng bức đã qua cửa sổ tranh chấp. Keystore TẠM riêng
    (nạp, dùng, xoá ngay) để không dính vào luồng mở phiên. -> {channel: (ok, tx_hash | lỗi)}."""
    alert = alert or (lambda text: None)
    res = {}
    if not channels:
        return res
    rpc_ms = rpc_timeout_ms()
    work = tempfile.mkdtemp(prefix="flop-direct-fin-")
    try:
        password = secrets.token_hex(24)
        actions_mask(password)
        base, ks = cli_command(work, [SECRET_ENV, PASSWORD_ENV], name=f"flop-direct-{secrets.token_hex(6)}")
        rc, so, se = runner(base + ["--output", "agent", "keys", "import", "--secret-env", SECRET_ENV,
                                    "--out", ks, "--password-env", PASSWORD_ENV, "--type", "ed25519"],
                            {SECRET_ENV: "0x" + fg._raw_priv(wkey).hex(), PASSWORD_ENV: password}, 120)
        imported = last_json(so) or {}
        if rc != 0 or not fg.same_account(imported.get("address") or "", addr):
            log(f"[direct] finalize: nạp keystore thất bại ({rc}) — thử lại lượt sau")
            return {c: (False, "keys import") for c in channels}
        for cid in channels:
            base, ks = cli_command(work, [PASSWORD_ENV], name=f"flop-direct-{secrets.token_hex(6)}")
            rc, so, se = runner(base + ["--network", network, "--rpc-timeout", str(rpc_ms), "--keystore", ks,
                                        "--password-env", PASSWORD_ENV, "--output", "agent", "channel", "finalize",
                                        cid], {PASSWORD_ENV: password}, 180 + rpc_ms // 1000)
            if rc == 0:
                tx = str((last_json(so) or {}).get("tx_hash") or "")[:80]
                res[cid] = (True, tx)
                log(f"[direct] đã finalize kênh settle cưỡng bức {cid[:12]}… (tx {tx[:12]}…)")
            else:
                msg = str((last_json(se) or {}).get("message") or (se or "").strip()[-160:] or f"exit {rc}")[:160]
                res[cid] = (False, msg)
                log(f"[direct] finalize kênh {cid[:12]}… lỗi: {msg}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return res


def recover_command(env_names):
    """Lệnh docker chạy `node` trong image CLI (cwd /app để resolve SDK của image) | None khi dùng CLI cục bộ
    (FLOP_DIRECT_CLI: không có image để mượn SDK -> không tự lấy lại escrow)."""
    if _env("FLOP_DIRECT_CLI"):
        return None
    image = _env("FLOP_DIRECT_IMAGE") or DEFAULT_IMAGE
    if image_problem(image):
        image = DEFAULT_IMAGE
    cmd = ["docker", "run", "--rm", "--network", docker_network(), "-w", "/app", "--entrypoint", "node",
           "--name", f"flop-direct-{secrets.token_hex(6)}"]
    for n in env_names:
        cmd += ["-e", n]
    return cmd + [image]


def recover_rpc(network: str) -> str:
    v = _env("FLOP_DIRECT_RECOVER_RPC")
    return v if v.startswith("wss://") else RECOVER_RPC.get(network, "")


def recover_channels(channels, *, wkey, addr: str, network: str, runner, log=print) -> dict:
    """Chạy flop_recover.mjs cho các kênh của ví -> {channel: dòng JSON của script} (state, action, ok, tx, error).
    Seed chỉ đi qua biến môi trường của container (như `keys import`), không nằm trên dòng lệnh."""
    res = {}
    rpc = recover_rpc(network)
    if not channels or not rpc:
        return res
    base = recover_command(RECOVER_ENV)
    if base is None:
        log("[direct] lấy lại escrow cần image Docker của CLI (FLOP_DIRECT_CLI đang đặt) — bỏ qua")
        return res
    try:
        with open(RECOVER_SCRIPT, encoding="utf-8") as f:
            script = f.read()
    except OSError as e:
        log(f"[direct] thiếu {os.path.basename(RECOVER_SCRIPT)} ({type(e).__name__}) — không lấy lại escrow được")
        return res
    rpc_ms = rpc_timeout_ms()
    env = {"FLOP_RECOVER_SECRET": "0x" + fg._raw_priv(wkey).hex(), "FLOP_RECOVER_RPC": rpc,
           "FLOP_RECOVER_CHANNELS": ",".join(channels), "FLOP_RECOVER_ADDR": addr,
           "FLOP_RECOVER_RPC_TIMEOUT_MS": str(rpc_ms)}
    rc, so, se = runner(base + ["--input-type=module", "-e", script], env, 120 + 90 * len(channels) + rpc_ms // 1000)
    want = {str(c).lower() for c in channels}
    for line in (so or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and str(d.get("channel") or "").lower() in want:
            res[str(d["channel"]).lower()] = d
    if not res:
        msg = str((last_json(so) or {}).get("error") or (se or "").strip()[-160:] or f"exit {rc}")[:160]
        log(f"[direct] lấy lại escrow: không có kết quả ({msg})")
    return res


def chain_own_channels(addr: str, windows, *, network: str, runner=None) -> list:
    """Kênh ví `addr` mở trong các khung giờ `windows` ([(từ, tới)] giây), đọc THẲNG chain bằng flop_chainscan.mjs trong image CLI (không seed,
    không ký) -> các dòng cùng dạng explorer ?agent= mà bước tìm kênh mồ côi dùng: channelId, agent, miner, escrow (raw),
    openedAt (ms). Không chạy được / không có kết quả -> ném RuntimeError (caller coi như explorer lỗi)."""
    runner = runner or _run
    rpc = recover_rpc(network)
    base = recover_command(CHAIN_SCAN_ENV)
    if not rpc or base is None:
        raise RuntimeError("không có RPC / image để đọc chain")
    with open(CHAIN_SCAN_SCRIPT, encoding="utf-8") as f:
        script = f.read()
    rpc_ms = rpc_timeout_ms()
    wins = [[int(a), int(b)] for a, b in list(windows or [])[:20]]
    if not wins:
        return []
    env = {"FLOP_SCAN_RPC": rpc, "FLOP_SCAN_ADDR": addr, "FLOP_SCAN_WINDOWS": json.dumps(wins),
           "FLOP_SCAN_MAX_TX": str(CHAIN_SCAN_MAX_TX), "FLOP_SCAN_RPC_TIMEOUT_MS": str(rpc_ms)}
    rc, so, se = runner(base + ["--input-type=module", "-e", script], env, 300 + rpc_ms // 1000)
    rows, finished = [], False
    for line in (so or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("done") is True:
            finished = True
        elif _CHANNEL_RE.match(str(d.get("channelId") or "")) and fg.same_account(str(d.get("agent") or ""), addr):
            rows.append({k: d.get(k) for k in ("channelId", "agent", "miner", "escrow", "openedAt")})
    if not finished:
        msg = str((last_json(so) or {}).get("error") or (se or "").strip()[-160:] or f"exit {rc}")[:160]
        raise RuntimeError(f"đọc chain không xong ({msg})")
    return rows


def _hold_ok(h) -> bool:
    """Một khoản giữ hợp lệ: [ts, mạng, escrow] (dạng cũ) hoặc [ts, mạng, escrow, miner, mở_từ, mở_tới]."""
    return isinstance(h, list) and len(h) >= 3


def _hold_window(h) -> tuple:
    """(từ, tới) — giờ mở kênh (giây) mà khoản giữ `h` có thể ứng với."""
    if len(h) >= 6:
        try:
            return int(h[4]), int(h[5])
        except (TypeError, ValueError):
            pass
    ts = int(h[0] or 0)
    return ts - 300, ts + ORPHAN_LEGACY_SPAN_SEC


def _mark_orphan(g: dict, now: int, network: str, max_flop, miner: str = None, start: int = None,
                 span: int = None) -> None:
    """Phiên kết thúc KHÔNG RÕ có mở kênh hay không (CLI bị ngắt, thành công mà thiếu id, "outcome unknown", thoát lỗi
    không rõ, lượt bị giết giữa phiên): bật tìm kênh mồ côi và GIỮ escrow của phiên đó trong `unknown_escrow` =
    [[ts, mạng, escrow, miner, mở_từ, mở_tới]]. Kênh có thể đã settle trên chain mà chưa có trong danh sách chờ; không
    giữ thì cổng đứng tên của gateway đọc phần chain tăng đó thành "gateway đã đứng tên ví mình" và xác nhận nhầm (rồi
    sổ vượt chain -> đọc thấp -> có thể mở kỳ chain mới nhầm). `start` = giờ bắt đầu phiên, `span` = thời hạn phiên:
    chỉ kênh của miner đó mở trong khoảng này mới được nhận là kênh của phiên (xem ORPHAN_MATCH_SKEW_SEC)."""
    g["orphan_since"] = min(int(g.get("orphan_since") or now), now)
    g["orphan_last"] = max(int(g.get("orphan_last") or 0), int(now))     # cửa sổ tìm gia hạn theo lần ngắt mới nhất
    held = [h for h in (g.get("unknown_escrow") or []) if _hold_ok(h)]
    try:
        esc = _flop_str(Decimal(str(max_flop))) if max_flop is not None else _flop_str(DEFAULT_ESCROW_CAP)
    except (InvalidOperation, ValueError):
        esc = _flop_str(DEFAULT_ESCROW_CAP)
    start = int(start if start is not None else now)
    span = int(span or ORPHAN_LEGACY_SPAN_SEC)
    hold = [int(now), network, esc, str(miner or ""), start - ORPHAN_MATCH_SKEW_SEC, start + span]
    g["unknown_escrow"] = (held + [hold])[-20:]


def _never_started(cmd, rc) -> bool:
    """`docker run` không khởi động được container (125 lỗi daemon, 126/127 lệnh không chạy được): CLI CHƯA chạy, chắc
    chắn chưa mở kênh nào."""
    return bool(cmd) and os.path.basename(str(cmd[0])).startswith("docker") and rc in (125, 126, 127)


def _short(cid: str) -> str:
    return str(cid or "")[:18].lower()


def _mark_done(g: dict, cid: str) -> None:
    done = [d for d in (g.get("done") or []) if isinstance(d, str) and d != _short(cid)]
    g["done"] = (done + [_short(cid)])[-DONE_KEEP:]


def _mkey(miner: str) -> str:
    """Khoá trạng thái theo MINER (khoá công khai hex) — cùng ví khác prefix SS58 là một miner."""
    pk = fg.account_pubkey(miner)
    return pk.hex() if pk else str(miner)


def miner_health(rows, now: int) -> tuple:
    """(nhãn, số kênh PAID trong HEALTH_STALE_SEC, giờ PAID mới nhất | None) từ các kênh explorer của MỘT miner.
    "ok" = có kênh PAID mở trong cửa sổ; "stale" = có kênh nhưng PAID mới nhất (nếu có) cũ hơn cửa sổ, HOẶC
    HEALTH_DEGRADED_N kênh đã có kết cục gần nhất đều không PAID (đang hỏng); "new" = chưa có kênh nào (miner mới /
    explorer chưa có dữ liệu: không đủ bằng chứng để bỏ qua)."""
    paid, seen, decided = [], False, []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            t = int(r.get("openedAt")) // 1000
        except (TypeError, ValueError):
            continue
        seen = True
        pay = str(r.get("paymentStatus") or "").upper()
        if pay == "PAID":
            paid.append(t)
            decided.append((t, True))
        elif pay == "REFUNDED" or now - t > HEALTH_LOCKED_SEC:
            decided.append((t, False))                 # hoàn tiền, hoặc còn khoá quá lâu = miner không phục vụ xong
    if not seen:
        return "new", 0, None
    recent = [t for t in paid if now - t <= HEALTH_STALE_SEC]
    last_paid = max(paid) if paid else None
    decided.sort(key=lambda x: -x[0])
    tail = decided[:HEALTH_DEGRADED_N]
    if len(tail) >= HEALTH_DEGRADED_N and not any(ok for _, ok in tail):
        return "stale", len(recent), last_paid      # đang hỏng: chỉ thăm dò, dùng lại ngay khi PAID cho ai đó
    return ("ok" if recent else "stale"), len(recent), last_paid


def cached_health(saved, now: int) -> tuple:
    """Sức khoẻ đã lưu [nhãn, số PAID, giờ PAID mới nhất, kết cục gần nhất PAID, lúc đọc] -> bộ 4 như lúc đọc explorer,
    hoặc ("unknown", 0, None, None) khi không có / hỏng / cũ hơn HEALTH_CACHE_SEC. "ok" mà PAID mới nhất đã quá
    HEALTH_STALE_SEC tính tới `now` thì hạ thành "stale" (miner có thể đã ngừng trả trong lúc explorer sập)."""
    try:
        label, n, last_paid, latest_ok, at = saved
        at, n = int(at), int(n)
        last_paid = None if last_paid is None else int(last_paid)
    except (TypeError, ValueError):
        return "unknown", 0, None, None
    if label not in ("ok", "stale", "new") or not 0 <= now - at <= HEALTH_CACHE_SEC:
        return "unknown", 0, None, None
    if label == "ok" and (last_paid is None or now - last_paid > HEALTH_STALE_SEC):
        label = "stale"
    return label, n, last_paid, latest_ok if latest_ok in (True, False) else None


def paid_escrow_floor(rows):
    """Escrow nhỏ nhất (FLOP, Decimal) trong các kênh PAID của MỘT miner (mọi agent) trên explorer, hoặc None khi chưa
    đủ FLOOR_MIN_PAID kênh PAID — không đủ bằng chứng thì không chặn."""
    vals = []
    for r in rows or []:
        if not isinstance(r, dict) or str(r.get("paymentStatus") or "").upper() != "PAID":
            continue
        v = _flop(r.get("escrow"))
        if v is not None and v > 0:
            vals.append(v)
    return min(vals) if len(vals) >= FLOOR_MIN_PAID else None


def own_history_rank(st: dict, now: int) -> int:
    """0 = phiên gần nhất của ví với miner này (trong OWN_HISTORY_SEC) xong; 2 = lỗi / không rõ kết quả, hoặc đang có
    chuỗi lỗi; 1 = không có lịch sử gần đây."""
    st = st if isinstance(st, dict) else {}
    ok, bad = int(st.get("own_ok") or 0), int(st.get("own_fail") or 0)
    ok = ok if now - ok <= OWN_HISTORY_SEC else 0
    bad = bad if now - bad <= OWN_HISTORY_SEC else 0
    if int(st.get("fail_streak") or 0) or (bad and bad >= ok):
        return 2
    return 0 if ok else 1


def miner_paid_rate(rows, now: int, max_escrow=None) -> tuple:
    """(số kênh PAID, số kênh đã có kết cục) của MỘT miner (mọi agent) mở trong HEALTH_RATE_SEC. Kết cục = PAID, hoàn
    tiền, hoặc còn khoá quá HEALTH_LOCKED_SEC. `max_escrow` (FLOP): chỉ đếm kênh escrow trong [x0.25, x1.05] của nó
    nếu có đủ HEALTH_RATE_MIN kết cục cỡ đó; không thì đếm mọi kênh."""
    lim = None
    try:
        cap = Decimal(str(max_escrow)) * 10 ** 18 if max_escrow else None
        lim = (cap / 4, cap * Decimal("1.05")) if cap and cap > 0 else None
    except (InvalidOperation, ValueError):
        lim = None

    def count(band):
        paid = dec = 0
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            try:
                t = int(r.get("openedAt")) // 1000
            except (TypeError, ValueError):
                continue
            if not 0 <= now - t <= HEALTH_RATE_SEC:
                continue
            if band:
                try:
                    if not lim[0] <= Decimal(str(r.get("escrow"))) <= lim[1]:
                        continue
                except (InvalidOperation, ValueError, TypeError):
                    continue
            pay = str(r.get("paymentStatus") or "").upper()
            if pay == "PAID":
                paid += 1
                dec += 1
            elif pay == "REFUNDED" or now - t > HEALTH_LOCKED_SEC:
                dec += 1
        return paid, dec

    if lim is not None:
        p, d = count(True)
        if d >= HEALTH_RATE_MIN:
            return p, d
    return count(False)


def own_note(ms: dict, miner, ok: bool, ts: int) -> None:
    """Ghi một kết cục kênh của CHÍNH VÍ với miner (True = PAID, False = hoàn tiền)."""
    if not miner or not isinstance(ms, dict):
        return
    st = ms.setdefault(_mkey(miner), {})
    if not isinstance(st, dict):
        return
    hist = [h for h in (st.get("own_hist") or []) if isinstance(h, list) and len(h) == 2]
    st["own_hist"] = (hist + [[int(ts), 1 if ok else 0]])[-OWN_HIST_KEEP:]


def own_rate(st: dict, now: int) -> tuple:
    """(PAID, kết cục) của chính ví với miner trong OWN_HISTORY_SEC."""
    hist = [h for h in ((st or {}).get("own_hist") or []) if isinstance(h, list) and len(h) == 2]
    recent = [h for h in hist if 0 <= now - int(h[0] or 0) <= OWN_HISTORY_SEC]
    return sum(1 for h in recent if h[1]), len(recent)


def cycle_spent(g: dict, ms: dict, now: int, window: int) -> bool:
    """Ví đã có chi TÍNH ĐƯỢC trong `window` giây: một kênh PAID (own_hist), hoặc một phiên CLI báo xong mà kênh còn
    chờ đối soát. Phiên "xong" rồi bị HOÀN thì không tính — kênh hoàn không phải chi (và có thể không đủ để faucet cấp
    lại)."""
    paid = [int(h[0] or 0) for st in (ms or {}).values() if isinstance(st, dict)
            for h in (st.get("own_hist") or []) if isinstance(h, list) and len(h) == 2 and h[1]]
    if any(0 <= now - t < window for t in paid):
        return True
    waiting = any(isinstance(p, dict) and p.get("channel") and not p.get("error") for p in (g.get("pending") or []))
    ok = max([int(st.get("own_ok") or 0) for st in (ms or {}).values() if isinstance(st, dict)] or [0])
    return waiting and bool(ok) and 0 <= now - ok < window


def miner_status_bad(info) -> str:
    """Lý do miner HỎNG RÕ RÀNG theo explorer (/api/miners/<addr>), hoặc ''. Không có dữ liệu -> ''."""
    if not isinstance(info, dict):
        return ""
    if info.get("blacklisted") is True:
        return "blacklisted"
    if info.get("isActive") is False:
        return "không active"
    av = info.get("availability")
    if isinstance(av, str) and av and av.lower() not in _MINER_OK_AVAIL:
        return f"availability={av[:20]}"
    return ""


def rate_tier(rate) -> int:
    """Bậc 0..10 từ (PAID, kết cục) đã làm trơn; không có dữ liệu -> 5 (trung tính)."""
    try:
        p, d = int(rate[0]), int(rate[1])
    except (TypeError, ValueError, IndexError):
        return 5
    if d <= 0 or not 0 <= p <= d:
        return 5
    return int(10 * (p + 1) / (d + 2))


def latest_outcome_paid(rows, now: int):
    """Kết cục của kênh GẦN NHẤT đã có kết cục của một miner (mọi agent): True = PAID, False = hoàn tiền hoặc còn khoá
    quá HEALTH_LOCKED_SEC, None = chưa có kênh nào có kết cục."""
    best = None
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            t = int(r.get("openedAt")) // 1000
        except (TypeError, ValueError):
            continue
        pay = str(r.get("paymentStatus") or "").upper()
        if pay == "PAID":
            ok = True
        elif pay == "REFUNDED" or now - t > HEALTH_LOCKED_SEC:
            ok = False
        else:
            continue
        if best is None or t > best[0]:
            best = (t, ok)
    return None if best is None else best[1]


def _health_on() -> bool:
    return _env("FLOP_DIRECT_HEALTH").lower() not in ("off", "0", "false", "no")


def _note_unknown(st: dict, since: int, nonce, escrow, day: str) -> None:
    """Ghi kèm khoản giữ "không rõ kết quả" của một miner: nonce ví TRƯỚC phiên (None = không đọc được -> không gỡ
    sớm), giờ giữ (= ts của khoản giữ escrow trong `unknown_escrow`), escrow và ngày UTC đã cộng vào trần ngày."""
    st["unknown_since"] = int(since)
    if isinstance(nonce, int) and not isinstance(nonce, bool) and nonce >= 0:
        st["unknown_nonce"] = nonce
    else:
        st.pop("unknown_nonce", None)
    st["unknown_escrow"] = str(escrow) if escrow is not None else None
    st["unknown_day"] = day


_FORGET_RE = re.compile(r"^0x[0-9a-fA-F]{12,64}$")
# Giao dịch của CHÍNH ví đóng kênh và hoàn escrow về ví: force-open miner không xác nhận thì CLI gọi expireForceOpen.
# Explorer xoá luôn kênh đó (404) -> trước đây kênh LỖI nằm chờ MISSING_DROP_SEC (48 giờ) và chặn miner suốt thời gian đó.
_REFUND_CALLS = {"expireforceopen", "timeout"}


def refunded_channel_ids(txs) -> set:
    """Id kênh (chữ thường) mà ví đã đóng-hoàn-tiền THÀNH CÔNG (computeChannel.expireForceOpen / timeout) trong các
    giao dịch explorer `txs` (/api/accounts/<ví>/transactions: method, section, params, success)."""
    out = set()
    for t in txs or []:
        if not isinstance(t, dict) or t.get("success") is not True:
            continue
        if str(t.get("section") or "").lower() != "computechannel":
            continue
        if str(t.get("method") or "").lower() not in _REFUND_CALLS:
            continue
        params = t.get("params")
        cid = str(params[0]) if isinstance(params, list) and params else ""
        if _CHANNEL_RE.match(cid):
            out.add(cid.lower())
    return out


def forget_channels(g: dict, ms: dict, *, now: int, fetch_channel, log=print) -> list:
    """Operator xác nhận (FLOP_DIRECT_FORGET = các id/tiền tố id kênh, >= 12 hex, ngăn bởi dấu phẩy/khoảng trắng) rằng
    những kênh LỖI đang chờ chưa từng được mở — vd. "open submission outcome unknown" trước khi có gỡ-theo-nonce: kênh
    lỗi chặn miner tới MISSING_DROP_SEC (48 giờ). Chỉ bỏ kênh vừa (a) có cờ lỗi, vừa (b) explorer KHÔNG có (404): kênh
    thật thì giữ nguyên dù operator ghi nhầm. Bỏ kênh = hết chặn miner đó (cả khoản giữ 6 giờ của cùng phiên), bỏ khoản
    giữ escrow mồ côi của phiên, trả lại phần trần ngày nếu cùng ngày UTC. Trả danh sách id đã bỏ."""
    raw = _env("FLOP_DIRECT_FORGET")
    if not raw:
        return []
    prefixes = [x.lower() for x in re.split(r"[\s,;]+", raw) if _FORGET_RE.match(x)]
    if not prefixes:
        return []
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    keep, gone = [], []
    for p in g.get("pending") or []:
        cid = str(p.get("channel") or "").lower() if isinstance(p, dict) else ""
        if not (cid and p.get("error") and any(cid.startswith(x) for x in prefixes)):
            keep.append(p)
            continue
        try:
            info = fetch_channel(cid)
        except Exception:
            keep.append(p)                              # không đọc được explorer: không bỏ
            continue
        if info is not None:
            keep.append(p)                              # kênh CÓ trên explorer: không phải kênh ma
            continue
        gone.append(cid)
        ts = int(p.get("ts") or 0)
        k = _mkey(p.get("miner") or "") if p.get("miner") else None
        st = ms.get(k) if k else None
        if isinstance(st, dict) and int(st.get("unknown_until") or 0) <= ts + UNKNOWN_HOLD_SEC + 120:
            for f in ("unknown_until", "unknown_nonce", "unknown_since", "unknown_escrow", "unknown_day"):
                st.pop(f, None)
        g["unknown_escrow"] = [h for h in (g.get("unknown_escrow") or [])
                               if not (_hold_ok(h) and abs(int(h[0] or 0) - ts) <= 5 and len(h) >= 4
                                       and h[3] and k and _mkey(h[3]) == k)]
        ds = g.get("day") if isinstance(g.get("day"), dict) else None
        try:
            esc = float(p.get("max_flop") or 0)
        except (TypeError, ValueError):
            esc = 0.0
        if ds and ds.get("day") == day == time.strftime("%Y-%m-%d", time.gmtime(ts)) and esc > 0:
            g["day"] = {"day": day, "escrow": round(max(0.0, float(ds.get("escrow") or 0) - esc), 9)}
        _mark_done(g, cid)
        log(f"[direct] bỏ kênh lỗi {cid[:14]}… (FLOP_DIRECT_FORGET, explorer không có) — gỡ chặn miner "
            f"{str(p.get('miner') or '')[:8]}…")
    if gone:
        g["pending"] = keep
        if not g.get("unknown_escrow"):
            g.pop("orphan_since", None)
            g.pop("orphan_last", None)
    return gone


def release_unknown_holds(g: dict, ms: dict, *, now: int, addr: str, nonce_fn, log=print) -> int:
    """Gỡ khoản giữ "không rõ kết quả" của các miner khi chain CHỨNG MINH phiên đó không gửi được gì: đã qua
    NONCE_RELEASE_SEC và nonce ví hiện tại == nonce lúc bắt đầu phiên. Gỡ: hết chặn miner, bỏ khoản giữ escrow mồ côi
    và kênh LỖI của đúng phiên đó, trả lại phần trần ngày (nếu còn cùng ngày UTC). Nonce đã tăng (có thể đã mở kênh)
    hoặc không đọc được -> giữ nguyên như cũ. Trả số miner được gỡ."""
    if nonce_fn is None:
        return 0
    due = [(k, st) for k, st in ms.items() if isinstance(st, dict) and int(st.get("unknown_until") or 0) > now
           and isinstance(st.get("unknown_nonce"), int)
           and now - int(st.get("unknown_since") or now) >= NONCE_RELEASE_SEC]
    if not due:
        return 0
    try:
        cur = nonce_fn(addr)
    except Exception:
        cur = None
    if not isinstance(cur, int) or isinstance(cur, bool):
        return 0
    freed = 0
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    for k, st in due:
        if cur != st["unknown_nonce"]:
            continue                                   # ví đã gửi giao dịch từ lúc đó: để đối soát kênh mồ côi xử lý
        since = int(st.get("unknown_since") or 0)
        g["unknown_escrow"] = [h for h in (g.get("unknown_escrow") or [])
                               if not (_hold_ok(h) and int(h[0] or 0) == since and len(h) >= 4
                                       and h[3] and _mkey(h[3]) == k)]
        g["pending"] = [p for p in (g.get("pending") or [])
                        if not (isinstance(p, dict) and p.get("error") and int(p.get("ts") or 0) == since
                                and p.get("miner") and _mkey(p["miner"]) == k)]
        ds = g.get("day") if isinstance(g.get("day"), dict) else None
        try:
            esc = float(st.get("unknown_escrow") or 0)
        except (TypeError, ValueError):
            esc = 0.0
        if ds and ds.get("day") == day == st.get("unknown_day") and esc > 0:
            g["day"] = {"day": day, "escrow": round(max(0.0, float(ds.get("escrow") or 0) - esc), 9)}
        for f in ("unknown_until", "unknown_nonce", "unknown_since", "unknown_escrow", "unknown_day"):
            st.pop(f, None)
        freed += 1
        log(f"[direct] gỡ khoản giữ miner {k[:8]}…: nonce ví vẫn {cur} — phiên trước không gửi được giao dịch nào")
    if freed and not g.get("unknown_escrow"):
        g.pop("orphan_since", None)
        g.pop("orphan_last", None)
    return freed


def _release_session_hold(ms: dict, p: dict) -> bool:
    """Kênh LỖI `p` (CLI báo id kênh kèm lỗi) đã có kết cục trên chain -> bỏ khoản giữ 6 giờ của ĐÚNG phiên đó
    (`hold` của kênh == unknown_since của miner). Kênh mồ côi tìm lại qua explorer không có `hold`: giữ như cũ."""
    if not (isinstance(p, dict) and p.get("error") and p.get("miner")):
        return False
    # Bản ghi cũ (trước khi có `hold`): kênh do CLI báo id có `model`, kênh mồ côi thì không; ts == giờ phiên.
    mark = p.get("hold") or (p.get("ts") if p.get("model") else None)
    if not mark:
        return False
    st = ms.get(_mkey(p["miner"]))
    if not isinstance(st, dict) or int(st.get("unknown_until") or 0) <= 0:
        return False
    if int(st.get("unknown_since") or -1) != int(mark):
        return False
    for f in ("unknown_until", "unknown_nonce", "unknown_since", "unknown_escrow", "unknown_day"):
        st.pop(f, None)
    return True


def _close_refunded(g: dict, ms: dict, p: dict, now: int, escrow=None) -> None:
    """Kênh `p` đã đóng và escrow về ví: thống kê, gỡ khoản giữ của phiên, đánh dấu xong, và trả phần giữ trong trần
    NGÀY (nếu kênh mở hôm nay) — kẻo miner hay hoàn kênh làm cạn trần ngày mà không chi được gì (~20 lần hoàn 100 FLOP
    = hết 2000). Kênh mở hôm trước: trần ngày đó đã qua. `escrow` (Decimal) dùng khi bản ghi không có max_flop."""
    st = dict(g.get("stats") or {})
    st["refunded"] = int(st.get("refunded") or 0) + 1
    g["stats"] = st
    _release_session_hold(ms, p)
    own_note(ms, p.get("miner"), False, now)
    if not p.get("error"):
        # Kênh phiên đã báo "xong" mà rốt cuộc bị hoàn. Kênh LỖI / mồ côi đã được đếm lúc phiên thất bại — không đếm lại.
        breaker_fail(g, p.get("miner"), f"kênh {str(p.get('channel') or '')[:12]}… bị hoàn (không PAID)", now)
    _mark_done(g, p["channel"])
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    dd = g.get("day") if isinstance(g.get("day"), dict) else {}
    if dd.get("day") == today and time.strftime("%Y-%m-%d", time.gmtime(int(p.get("ts") or 0))) == today:
        try:
            esc = Decimal(str(p["max_flop"])) if p.get("max_flop") else escrow
        except (InvalidOperation, ValueError):
            esc = None
        if esc:
            g["day"] = {"day": today, "escrow": round(max(0.0, float(dd.get("escrow") or 0) - float(esc)), 9)}


def run_step(state: dict, *, agent_key, now: int, network: str, fetch_channel, prompt: str = None,
             prompts=None, book_fn=None, deny=(), deadline=None, runner=None, alert=None, log=print,
             clock=time.time, offers_fn=None, price_fn=None, miner_cap_fn=None, balance_fn=None,
             indexer_url=None, own_channels_fn=None, checkpoint=None, spend_room=None, booked_fn=None,
             nonce_fn=None, rpc_ready_fn=None, own_txs_fn=None, miner_channels_fn=None,
             chain_channels_fn=None, ready_fn=None, miner_info_fn=None, fee_fn=None, sleep=time.sleep) -> dict:
    """Một nhịp mua trực tiếp: tối đa FLOP_DIRECT_MAX_PER_RUN phiên, xoay vòng các miner. Trả {"outcome", ...};
    KHÔNG ném lỗi. `book_fn(amount, channel_id, model, escrow=)` ghi sổ (None = chạy tập devnet, không ghi).
    `fetch_channel(channel_id)` -> dict explorer | None. `offers_fn(miner, model_hash)` -> các dòng
    /api/session-offers của miner. `prompts` = danh sách đề (mỗi phiên một đề, xoay theo prompt_idx).
    `price_fn(model_hash)` -> FLOP/GFLOP | None; `miner_cap_fn(miner)` -> GFLOP/s đã hiệu chuẩn | None (để định cỡ
    phiên khi chưa học được từ kênh của chính mình).
    `balance_fn(address)` -> số dư khả dụng FLOP | None: escrow được thu cho vừa (trừ FLOP_DIRECT_FEE_RESERVE),
    thiếu tiền thì dừng lượt (`low_balance`) thay vì gọi CLI để nhận lỗi rồi nghỉ 1 giờ.
    `indexer_url`: explorer của mạng, đưa vào CLI qua FLOP_INDEXER_URL — CLI chỉ tự đặt cho devnet; mạng khác SDK
    tìm offer ở http://127.0.0.1:4000 và `--via offer` thất bại. `own_channels_fn(address)` -> các kênh gần đây của
    ví (explorer ?agent=): sau một lần "không rõ kết quả" để tìm kênh mồ côi (CLI bị ngắt nên không biết id).
    `alert(text)` gửi cảnh báo (Telegram). Trạng thái bền trong state[KEY].

    `checkpoint()` (caller lưu state[KEY] xuống đĩa/KV) được gọi NGAY TRƯỚC mỗi lần chạy CLI mở phiên, với mốc
    `attempt` = phiên đang chạy, trần ngày đã giữ và các kênh đã mở trước đó trong lượt; và sau mỗi phiên. Lượt bị giết
    giữa phiên (timeout job, runner mất) thì lượt sau thấy `attempt` còn đó và xử lý như "không rõ kết quả" (giữ escrow,
    tìm kênh mồ côi, chặn miner 6 giờ) thay vì quên hẳn kênh và trần ngày.

    `spend_room()` -> FLOP còn được cam kết hôm nay dưới trần CHUNG của mọi đường mua (None = không có trần chung).

    `rpc_ready_fn()` -> '' khi RPC đủ mới để SDK ký | lý do. Gọi MỘT lần mỗi lượt ngay trước phiên đầu tiên; chưa sẵn
    sàng -> nghỉ chung RPC_BACKOFF_SEC, không chặn miner, không giữ trần ngày, không báo động.

    `own_txs_fn(address)` -> giao dịch gần đây của ví (explorer). Kênh LỖI mà explorer 404: nếu ví đã gọi
    expireForceOpen/timeout thành công cho kênh đó (miner không xác nhận force-open, CLI tự hoàn) thì coi là ĐÃ HOÀN
    ngay — gỡ chặn miner, trả phần trần ngày — thay vì chờ MISSING_DROP_SEC.

    `miner_channels_fn(miner)` -> kênh gần đây của miner trên explorer (mọi agent). Dùng chấm SỨC KHOẺ miner
    (FLOP_DIRECT_HEALTH): miner đang trả tiền thử trước, miner ngừng trả chỉ thăm dò mỗi STALE_PROBE_SEC. Lỗi đọc ->
    không đánh giá (giữ xoay vòng như cũ).

    `chain_channels_fn(address, windows)` -> kênh ví mở trong các khung giờ [(từ, tới)], đọc THẲNG chain
    (chain_own_channels). Chỉ dùng
    khi EXPLORER LỖI: (a) tìm kênh mồ côi thay explorer (tối đa mỗi CHAIN_SCAN_SEC); (b) kênh LỖI đã biết id mà explorer
    không đọc được vẫn được đưa đi lấy lại escrow (flop_recover.mjs tự đọc kênh ở block đã chốt, chain tự kiểm hạn).
    Giao dịch hoàn tiền thành công (có tx + số hoàn) -> coi là ĐÃ HOÀN ngay, không chờ explorer.

    `ready_fn(miner)` -> '' khi endpoint miner trả lời info-proof sẵn sàng (miner_ready) | lý do: gọi ngay trước mỗi
    phiên; không sẵn sàng thì bỏ qua miner đó NOT_READY_BACKOFF_SEC (không tính là lỗi phiên), thử miner kế.

    `fee_fn()` -> phí ước tính (FLOP) của một giao dịch mở kênh lúc này | None (chain_open_fee): phí cao hơn
    FLOP_DIRECT_FEE_MAX thì chờ lượt sau (tối đa FLOP_DIRECT_FEE_WAIT_H giờ), và escrow chừa đủ phí.

    `nonce_fn(address)` -> nonce ví trên chain | None. Đọc lúc bắt đầu mỗi phiên; khoản giữ "không rõ kết quả" được gỡ
    sớm (NONCE_RELEASE_SEC) khi nonce vẫn y nguyên = chain chứng minh không giao dịch nào của ví đã được ghi.

    Chốt chặn theo TỪNG MINER (một miner hỏng không làm dừng miner khác): nghỉ sau lỗi / không có offer, giữ
    6 giờ khi không rõ kết quả, và không mở kênh mới với miner còn kênh LỖI chưa xong (có thể đang khoá FLOP).
    Chốt chung: trần ngày, ngân sách thời gian của lượt, số kênh chờ explorer ghi nhận (FLOP_DIRECT_MAX_PENDING),
    tuỳ chọn CLI không được hỗ trợ (dừng 24 giờ), keystore không ra đúng địa chỉ ví."""
    runner = runner or _run
    alert = alert or (lambda text: None)
    t0 = clock()                                  # giờ bắt đầu một phiên = now + (clock() - t0)
    plist = [p for p in (prompts if prompts is not None else [prompt]) if p]
    g = dict(state.get(KEY) or {})
    out = {"outcome": "?", "opened": 0, "booked": 0, "booked_flop": 0.0, "settled": 0, "sessions": []}

    def done(outcome, **kw):
        out.update(outcome=outcome, **kw)
        g["last_outcome"], g["last_run"] = outcome, now
        state[KEY] = g
        return out

    # Đối soát kênh còn chờ chạy CẢ khi đã tắt / cấu hình lỗi / mọi miner bị chặn: tắt mua trực tiếp lúc còn kênh
    # chưa settle mà bỏ luôn đối soát thì kênh PAID không bao giờ vào sổ.
    has_pending = any(isinstance(p, dict) and p.get("channel") for p in (g.get("pending") or [])) \
        or bool(g.get("orphan_since")) or bool(g.get("attempt"))
    if not enabled() and not has_pending:
        return done("off")
    wkey = fg.wallet_key(agent_key)
    if wkey is None:
        return done("unconfigured", reason="chưa có khoá ví (FLOP_WALLET_SEED_HEX hoặc FLOP_WALLET_USE_DID=on)")
    addr = fg.wallet_address(wkey)
    ms = {k: dict(v) for k, v in (g.get("miners") or {}).items() if isinstance(v, dict)}
    # Miner bị nghỉ vì SDK của CHÍNH MÌNH không nhận runtime chain (trước khi có nhánh cli_outdated, 30/11 07:17Z): không
    # phải lỗi miner -> gỡ nghỉ, chuỗi lỗi và mốc "lỗi gần nhất".
    for st_m in ms.values():
        if str(st_m.get("wait_why") or "") == "RUNTIME_INCOMPATIBLE":
            for f in ("wait_until", "wait_why", "fail_streak", "own_fail"):
                st_m.pop(f, None)
    # Image CLI ĐỔI: lỗi phiên trước đó có thể do client cũ (30/11: v0.1.538 không nhận runtime 1014042, agent ghi
    # "session failed" cho từng miner và cho nghỉ tới 4 giờ, lý do lưu không phải RUNTIME_INCOMPATIBLE) -> xoá chuỗi lỗi /
    # nghỉ của MỌI miner một lần, thử lại bằng client mới. Khoản giữ "không rõ kết quả" (escrow có thể đang khoá) giữ nguyên.
    image_now = _env("FLOP_DIRECT_IMAGE") or DEFAULT_IMAGE
    if g.get("image") != image_now:
        cleared = 0
        for st_m in ms.values():
            if st_m.get("fail_streak") or st_m.get("wait_until"):
                cleared += 1
            for f in ("wait_until", "wait_why", "fail_streak", "own_fail"):
                st_m.pop(f, None)
        g.pop("wait_until", None)
        g.pop("wait_why", None)
        g["image"] = image_now
        if cleared:
            log(f"[direct] image CLI mới ({image_now.split('@')[0].rsplit(':', 1)[-1]}) — xoá lịch sử lỗi của {cleared} "
                "miner, thử lại bằng client mới")
    to_finalize = []
    to_recover = []
    # Lượt TRƯỚC bị giết giữa một phiên (mốc `attempt` lưu trước khi gọi CLI vẫn còn): không biết kênh đã mở chưa.
    att = g.pop("attempt", None)
    if isinstance(att, dict) and att.get("ts"):
        try:
            a_ts = int(att["ts"])
        except (TypeError, ValueError):
            a_ts = now
        a_miner = str(att.get("miner") or "")
        if a_miner:
            mk = _mkey(a_miner)
            # setdefault TRƯỚC: `ms.setdefault(mk, {})[...] = max(ms[mk]...)` tính vế phải trước nên KeyError khi miner
            # chưa có trạng thái -> lượt nào cũng ném lỗi ở đây, mốc `attempt` không bao giờ được xử lý.
            ms_mk = ms.setdefault(mk, {})
            ms_mk["unknown_until"] = max(int(ms_mk.get("unknown_until") or 0), a_ts + UNKNOWN_HOLD_SEC)
            _note_unknown(ms[mk], a_ts, att.get("nonce"), att.get("escrow"),
                          time.strftime("%Y-%m-%d", time.gmtime(a_ts)))
        _mark_orphan(g, a_ts, str(att.get("network") or network), att.get("escrow"), miner=a_miner, start=a_ts,
                     span=att.get("span"))
        alert(f"⚠️ FLOP direct: lượt trước bị NGẮT giữa phiên với miner {a_miner[:8]}… (escrow {att.get('escrow')} "
              f"FLOP) — không biết kênh đã mở chưa. Ngừng miner này {UNKNOWN_HOLD_SEC // 3600}h, tìm kênh của ví "
              f"{addr[:8]}… trên explorer trong {ORPHAN_WINDOW_SEC // 3600}h.")
    # 0) Kênh MỒ CÔI: lượt trước CLI bị ngắt / kết quả mơ hồ nên không biết id kênh -> tìm kênh của ví mình mở từ
    # lúc đó mà chưa theo dõi, thêm vào danh sách chờ (đánh dấu lỗi: chặn miner đó tới khi kênh xong, rồi ghi sổ
    # nếu PAID). Tìm trong ORPHAN_WINDOW_SEC; thêm lại không trùng nhờ danh sách chờ + `done`.
    pending = [p for p in (g.get("pending") or []) if isinstance(p, dict) and p.get("channel")]
    since = int(g.get("orphan_since") or 0)
    # Mỗi khoản giữ hết hạn theo tuổi CỦA NÓ; cửa sổ tìm tính từ lần ngắt GẦN NHẤT. Trước đây cửa sổ neo ở lần ngắt
    # ĐẦU: lần ngắt sau đó vài giờ bị xoá cả khoản giữ lẫn việc tìm khi cửa sổ cũ hết -> kênh mồ côi mất hẳn và chi
    # on-chain của nó bị cổng gateway đọc thành "gateway đứng tên ví mình" (kiểm thử ngẫu nhiên: 84.5 FLOP).
    held_all = [h for h in (g.get("unknown_escrow") or []) if _hold_ok(h)]
    held_live = [h for h in held_all if now - int(h[0] or 0) <= ORPHAN_WINDOW_SEC]
    if len(held_live) != len(held_all):
        alert(f"⚠️ FLOP direct: {len(held_all) - len(held_live)} phiên bị ngắt không tìm thấy kênh trên explorer sau "
              f"{ORPHAN_WINDOW_SEC // 3600}h — có thể CLI bị ngắt trước khi mở kênh; nếu không, kiểm ví {addr[:8]}… "
              "trên explorer/RPC (chi tiêu đó chưa vào sổ).")
        g["unknown_escrow"] = held_live
    last = int(g.get("orphan_last") or since or 0)
    if since and now - last > ORPHAN_WINDOW_SEC and not held_live:
        g.pop("orphan_since", None)
        g.pop("orphan_last", None)
        g.pop("unknown_escrow", None)
    chain_rows = []
    if held_live and (own_channels_fn is not None or chain_channels_fn is not None):
        known = {_short(p["channel"]) for p in pending} | set(g.get("done") or [])
        # Mỗi kênh chỉ thay cho MỘT khoản giữ mà nó khớp: cùng mạng, mở trong khoảng giờ của phiên bị ngắt, cùng miner
        # (khoản giữ dạng cũ không có miner thì bỏ qua điều kiện này). Kênh không khớp khoản giữ nào KHÔNG được nhận.
        holds = sorted(held_live, key=lambda h: int(h[0] or 0))

        def _take(rows, src):
            cands = []
            for r in rows:
                try:
                    cid = str(r.get("channelId") or "")
                    opened = int(r.get("openedAt") or 0) // 1000
                except (AttributeError, TypeError, ValueError):
                    continue
                if not _CHANNEL_RE.match(cid) or _short(cid) in known or opened <= 0:
                    continue
                if r.get("agent") and not fg.same_account(r.get("agent"), addr):
                    continue
                cands.append((opened, cid, r))
            for opened, cid, r in sorted(cands, key=lambda x: x[0]):
                rm = str(r.get("miner") or "")
                j = next((j for j, h in enumerate(holds)
                          if h[1] == network and _hold_window(h)[0] <= opened <= _hold_window(h)[1]
                          and not (len(h) >= 4 and h[3] and rm and not fg.same_account(h[3], rm))), None)
                if j is None:
                    continue
                h = holds.pop(j)
                rec = {"channel": cid.lower(), "ts": opened or now, "network": network,
                       "miner": rm, "error": f"mồ côi (CLI bị ngắt, tìm lại qua {src})"}
                if h[0]:
                    # Khoản giữ 6 giờ của ĐÚNG phiên này (unknown_since của miner == ts khoản giữ): kênh có kết cục trên
                    # chain (hoàn / trả) thì gỡ luôn, không chặn miner đủ 6 giờ (30/11: 4 miner bị giữ dù cọc đã lấy lại).
                    rec["hold"] = int(h[0])
                esc = _flop(r.get("escrow"))
                if esc:
                    rec["max_flop"] = _flop_str(esc)   # escrow THẬT (cổng gateway trừ đúng số, không lấy trần)
                pending.append(rec)
                known.add(_short(cid))
                alert(f"⚠️ FLOP direct: tìm thấy kênh {cid[:18]}… của ví mình mà CLI không báo id (lượt bị ngắt) — đã đưa "
                      "vào theo dõi; PAID thì ghi sổ, còn mở thì chặn miner đó tới khi xong.")

        rows, failed = [], own_channels_fn is None
        if own_channels_fn is not None:
            try:
                rows = own_channels_fn(addr) or []
            except Exception as e:
                failed = True
                log(f"[direct] tìm kênh mồ côi lỗi ({type(e).__name__}) — thử lại lượt sau")
        if not failed:
            _take(rows, "explorer")
        # Đọc thẳng chain khi explorer lỗi, HOẶC explorer trả lời nhưng vẫn không có kênh của một khoản giữ đã quá
        # ORPHAN_CHAIN_AFTER_SEC: kênh force-open miner KHÔNG nhận (PendingAck) không hiện trên explorer (01/12: kênh
        # 0x4183… của edge-12 — explorer 404, 2 FLOP khoá, trần ngày bị giữ) nên trước đây không bao giờ được tìm thấy và
        # lấy lại. Chậm (~30-60 s) nên có nhịp riêng; khung giờ của từng khoản giữ (nới lệch đồng hồ), mới nhất trước.
        late = holds if failed else [h for h in holds if now - int(h[0] or 0) >= ORPHAN_CHAIN_AFTER_SEC]
        if late and chain_channels_fn is not None and now - int(g.get("chain_scan_at") or 0) >= CHAIN_SCAN_SEC \
                and (deadline is None or clock() + 400 < deadline):
            g["chain_scan_at"] = now
            wins = [(_hold_window(h)[0] - ORPHAN_MATCH_SKEW_SEC, _hold_window(h)[1] + ORPHAN_MATCH_SKEW_SEC)
                    for h in sorted(late, key=lambda h: -int(h[0] or 0))[:CHAIN_SCAN_MAX_WINDOWS]]
            try:
                chain_rows = list(chain_channels_fn(addr, wins) or [])
                log(f"[direct] {'explorer lỗi' if failed else 'explorer không có kênh của phiên bị ngắt'} — đọc chain: "
                    f"{len(chain_rows)} kênh ví trong {len(wins)} khung phiên bị ngắt")
                _take(chain_rows, "chain")
            except Exception as e:
                chain_rows = []
                log(f"[direct] tìm kênh mồ côi trên chain lỗi ({str(e)[:120] or type(e).__name__}) — thử lại sau")
        if len(holds) != len(held_live):
            g["unknown_escrow"] = holds                # kênh đã tìm thấy thay cho khoản giữ của nó

    # 0b) Kênh MẤT DẤU: một lượt GHI KV LỖI rồi lượt sau khôi phục cache CŨ -> cả state.json lẫn KV quên kênh vừa mở (CLI
    # đã báo id, nên không có khoản giữ nào để tìm như trên). Chain vẫn nhớ: kênh đứng tên ví mở SAU phiên cuối mà state
    # biết (`last_attempt`), chưa theo dõi, chưa hoàn -> đưa lại vào danh sách chờ để ghi sổ / finalize. Kênh đã ghi sổ
    # (state cũ chưa biết) bị sổ chặn ghi trùng theo direct_refs. Không có bước này kênh PAID không bao giờ vào sổ (fuzz).
    # Chỉ khi state CÓ mốc phiên trước: không có thì không phân biệt được kênh của agent với kênh đứng tên ví do nơi khác mở
    # (cùng lý do tìm kênh mồ côi chỉ nhận kênh khớp một khoản giữ).
    # Thêm: kênh đã xử lý (`done`) mà SỔ chưa ghi — sổ token ghi KV lỗi rồi cache cũ tua sổ về trước lần ghi, còn trạng
    # thái mua trực tiếp (KV khác, ghi được) vẫn nói "xong" -> đưa lại vào chờ để ghi sổ (cần booked_fn: chỉ testnet).
    floor = int(g.get("last_attempt") or 0)
    if ((floor or booked_fn is not None) and own_channels_fn is not None
            and now - int(g.get("lost_sweep_at") or 0) >= LOST_SWEEP_SEC):
        g["lost_sweep_at"] = now
        try:
            rows = own_channels_fn(addr) or []
        except Exception as e:
            rows = []
            log(f"[direct] quét kênh mất dấu lỗi ({type(e).__name__}) — thử lại sau")
        tracked = {_short(p["channel"]) for p in pending}
        done_set = set(g.get("done") or [])
        known = tracked | done_set
        for r in rows:
            try:
                cid = str(r.get("channelId") or "")
                opened = int(r.get("openedAt") or 0) // 1000
            except (AttributeError, TypeError, ValueError):
                continue
            if (not _CHANNEL_RE.match(cid) or not fg.same_account(str(r.get("agent") or ""), addr)
                    or str(r.get("paymentStatus") or "").upper() == "REFUNDED"
                    # Chỉ miner agent đã mua TRỰC TIẾP: kênh gateway đứng tên ví (nếu FLOP ghi như vậy) không bị nhận nhầm.
                    or _mkey(str(r.get("miner") or "")) not in ms):
                continue
            sc = _short(cid)
            if sc in tracked:
                continue
            if sc in done_set:
                try:
                    unbooked = (booked_fn is not None and str(r.get("paymentStatus") or "").upper() == "PAID"
                                and not booked_fn(cid))
                except Exception:
                    unbooked = False
                if not unbooked:
                    continue
                g["done"] = [d for d in (g.get("done") or []) if d != sc]
                why = "đã xử lý nhưng sổ chưa ghi (sổ bị tua về bản cũ)"
            elif floor and opened >= floor:              # kênh đã biết đã bị loại ở trên; mở đúng giây phiên cuối vẫn có thể mất
                why = "mất dấu (state/KV cũ, tìm lại qua explorer)"
            else:
                continue
            rec = {"channel": cid.lower(), "ts": opened, "network": network, "miner": str(r.get("miner") or ""),
                   "error": why}
            esc = _flop(r.get("escrow"))
            if esc:
                rec["max_flop"] = _flop_str(esc)
            pending.append(rec)
            tracked.add(sc)
            alert(f"⚠️ FLOP direct: kênh {cid[:18]}… đứng tên ví mình — {why} — đã đưa lại vào theo dõi để ghi sổ.")

    # 1) Đối soát kênh đã mở ở các lượt trước.
    keep = []
    _refunds = {}

    def refunded_by_wallet(cid):
        # Đọc giao dịch ví MỘT lần mỗi lượt, chỉ khi có kênh lỗi 404; lỗi đọc -> coi như không biết (giữ như cũ).
        if "ids" not in _refunds:
            try:
                _refunds["ids"] = refunded_channel_ids(own_txs_fn(addr))
            except Exception as e:
                log(f"[direct] đọc giao dịch ví lỗi ({type(e).__name__}) — thử lại lượt sau")
                _refunds["ids"] = set()
        return str(cid or "").lower() in _refunds["ids"]

    for p in pending:
        if p.get("network") and p.get("network") != network:
            # Kênh của mạng khác (chuyển devnet <-> testnet): explorer mạng này luôn 404, cũng không ghi sổ được ở
            # chế độ này — giữ lại chỉ chặn miner / chiếm chỗ FLOP_DIRECT_MAX_PENDING suốt 48 giờ.
            st = dict(g.get("stats") or {})
            st["other_network"] = int(st.get("other_network") or 0) + 1
            g["stats"] = st
            _mark_done(g, p["channel"])
            log(f"[direct] bỏ theo dõi kênh {p['channel'][:12]}… của mạng {p.get('network')} (đang chạy {network})")
            continue
        try:
            info = fetch_channel(p["channel"])
        except Exception as e:
            log(f"[direct] đọc kênh {p['channel'][:12]}… lỗi ({type(e).__name__}) — thử lại lượt sau")
            # Explorer lỗi mà kênh LỖI đã quá hạn: vẫn thử lấy lại escrow — flop_recover.mjs đọc kênh trên chain (block
            # đã chốt) và chỉ gọi expireForceOpen/timeout khi chain cho phép; kênh đang settle/đã đóng thì không đụng.
            if (chain_channels_fn is not None and p.get("error") and not p.get("rec_tx") and not p.get("chain_final")
                    and now - int(p.get("ts") or now) >= RECOVER_FIRST_SEC
                    and now - int(p.get("rec_at") or 0) >= RECOVER_RETRY_SEC
                    and int(p.get("rec_tries") or 0) < RECOVER_MAX_TRIES):
                to_recover.append(p["channel"])
            keep.append(p)
            continue
        kind, amount = classify_channel(info, addr)
        if kind == "missing" and p.get("error") and own_txs_fn is not None and refunded_by_wallet(p["channel"]):
            kind = "refunded"                          # force-open hết hạn, ví đã tự lấy lại escrow (explorer xoá kênh)
            log(f"[direct] kênh lỗi {p['channel'][:12]}… đã được ví hoàn (expireForceOpen) — gỡ chặn miner "
                f"{str(p.get('miner') or '')[:8]}…")
        if kind == "paid":
            if p.get("network") == network and book_fn and amount > 0:
                # Settle HỢP TÁC trả hết escrow (99% miner + 1% phí kiểm toán, không về ví) -> ví mất cả escrow.
                # Settle cưỡng bức trả theo khối lượng, phần còn lại có thể hoàn -> chỉ trừ số đã trả (không đoán).
                coop = info.get("cooperative")
                esc = None
                if coop is True or (coop is None and not p.get("force")):
                    esc = _flop(info.get("escrow")) or (Decimal(str(p["max_flop"])) if p.get("max_flop") else None)
                r = book_fn(amount, p["channel"], p.get("model") or "", escrow=esc) or {}
                if r.get("outcome") not in ("direct_settled", "duplicate"):
                    log(f"[direct] ⚠️ không ghi được sổ cho kênh {p['channel'][:12]}… ({r.get('outcome')})")
                    keep.append(p)
                    continue
                if r.get("outcome") == "direct_settled":
                    out["booked"] += 1
                    out["booked_flop"] += float(amount)
            out["settled"] += 1                        # PAID trên explorer (cả khi tập devnet, không ghi sổ)
            st = dict(g.get("stats") or {})
            st["paid"] = int(st.get("paid") or 0) + 1
            st["paid_flop"] = round(float(st.get("paid_flop") or 0) + float(amount), 9)
            g["stats"] = st
            _learn(g, ms, p, info)
            _release_session_hold(ms, p)
            own_note(ms, p.get("miner"), True, now)
            breaker_ok(g)
            _mark_done(g, p["channel"])
            log(f"[direct] kênh {p['channel'][:12]}… đã settle đứng tên ví mình: {float(amount):.6g} FLOP"
                + ("" if book_fn else " (" + network + ", không ghi sổ)"))
        elif kind == "refunded":
            _close_refunded(g, ms, p, now, _flop((info or {}).get("escrow")))
            log(f"[direct] kênh {p['channel'][:12]}… đóng không trả tiền (hoàn escrow, 0 FLOP)")
        elif kind == "foreign":
            alert(f"⚠️ FLOP direct: kênh {p['channel'][:18]}… KHÔNG đứng tên ví agent theo explorer — không ghi sổ.")
            _mark_done(g, p["channel"])
        elif kind == "missing" and now - int(p.get("ts") or now) >= MISSING_DROP_SEC:
            # Explorer 404 cả hai ngày: chain reset / indexer mất dữ liệu / CLI báo id không tồn tại. Giữ mãi thì
            # đủ FLOP_DIRECT_MAX_PENDING là dừng hẳn (kênh lỗi thì chặn miner mãi) -> bỏ theo dõi và báo để kiểm tay.
            st = dict(g.get("stats") or {})
            st["missing"] = int(st.get("missing") or 0) + 1
            g["stats"] = st
            _mark_done(g, p["channel"])
            alert(f"⚠️ FLOP direct: kênh {p['channel'][:18]}… vẫn không có trên explorer sau "
                  f"{MISSING_DROP_SEC // 3600}h — bỏ theo dõi (không ghi sổ). Kiểm ví {addr[:8]}… trên RPC nếu nghi FLOP bị khoá.")
        else:
            age = now - int(p.get("ts") or now)
            if kind == "posted" and not p.get("force"):
                p = {**p, "force": True}            # explorer cho thấy settle cưỡng bức (kênh mồ côi / khôi phục từ KV)
            if p.get("force"):
                # Settle cưỡng bức: chờ cửa sổ tranh chấp 7 ngày là BÌNH THƯỜNG — không báo "kẹt" sau 6 giờ.
                if p.get("fin_tx"):
                    # Đã finalize thành công: chỉ chờ explorer ghi PAID, KHÔNG gọi lại (lần sau sẽ lỗi vì kênh đã xong,
                    # tốn phí và báo nhầm "thất bại"). Quá FINALIZE_RETRY_SEC × 3 mà chưa PAID thì báo một lần.
                    if now - int(p.get("fin_at") or now) >= FINALIZE_RETRY_SEC * FINALIZE_MAX_TRIES \
                            and not p.get("fin_alerted"):
                        p = {**p, "fin_alerted": now}
                        alert(f"⚠️ FLOP direct: kênh {p['channel'][:18]}… đã finalize (tx {str(p['fin_tx'])[:18]}…) "
                              f"{FINALIZE_MAX_TRIES} ngày mà explorer chưa ghi PAID — kiểm kênh trên explorer/RPC.")
                elif age >= FINALIZE_AFTER_SEC and now - int(p.get("fin_at") or 0) >= FINALIZE_RETRY_SEC \
                        and int(p.get("fin_tries") or 0) < FINALIZE_MAX_TRIES:
                    to_finalize.append(p["channel"])
                keep.append(p)
                continue
            if (age >= RECOVER_FIRST_SEC and kind in ("open", "missing") and not p.get("rec_tx")
                    and now - int(p.get("rec_at") or 0) >= RECOVER_RETRY_SEC
                    and int(p.get("rec_tries") or 0) < RECOVER_MAX_TRIES):
                to_recover.append(p["channel"])        # quá hạn mà chưa xong: thử lấy lại escrow (chain tự kiểm hạn)
            if age >= PENDING_ALERT_SEC and not p.get("alerted"):
                p = {**p, "alerted": now}
                alert(f"⚠️ FLOP direct: kênh {p['channel'][:18]}… chưa xong sau "
                      f"{(now - int(p.get('ts') or now)) // 3600}h ({kind}). FLOP có thể đang bị khoá on-chain "
                      "tới hạn — kiểm kênh trên explorer/RPC.")
            keep.append(p)
    g["pending"] = keep[-PENDING_KEEP:]
    out["booked_flop"] = round(out["booked_flop"], 9)
    g["miners"] = ms                          # công suất vừa học không mất khi lượt dừng sớm ở các chốt dưới
    # Settle cưỡng bức đã qua cửa sổ tranh chấp -> tự finalize (tối đa FINALIZE_MAX_TRIES lần, mỗi ngày một lần). Chạy
    # TRƯỚC các chốt "đã tắt / cấu hình lỗi / mọi miner bị chặn": tắt mua trực tiếp không được để escrow của kênh cũ
    # nằm khoá mãi và chi tiêu của nó không bao giờ được tính.
    if to_finalize and (deadline is None or clock() + 120 + 180 * len(to_finalize) < deadline):
        results = finalize_channels(to_finalize, wkey=wkey, addr=addr, network=network, runner=runner, log=log,
                                    alert=alert)
        for p in g["pending"]:
            if p.get("channel") in results:
                ok, info_s = results[p["channel"]]
                p["fin_at"], p["fin_tries"] = now, int(p.get("fin_tries") or 0) + 1
                if ok:
                    p["fin_tx"] = info_s
                elif p["fin_tries"] >= FINALIZE_MAX_TRIES:
                    alert(f"⚠️ FLOP direct: finalize kênh settle cưỡng bức {p['channel'][:18]}… thất bại "
                          f"{p['fin_tries']} lần ({info_s[:100]}) — FLOP còn khoá, chi tiêu chưa được tính; kiểm tay.")
    # Explorer sập: MỌI kênh của ví mà chain vừa liệt kê (khung các phiên bị ngắt), chưa xử lý xong, cũng đi lấy lại escrow —
    # kể cả kênh không khớp khoản giữ nào và kênh đã theo dõi nhưng hết lượt thử. An toàn: flop_recover.mjs chỉ hoàn kênh
    # ĐỨNG TÊN VÍ đang PendingAck/Open QUÁ HẠN (tiền về chính ví), kênh khác chỉ đọc. Lượt 30/11 06:28Z: chain liệt kê 14
    # kênh mà 7 kênh PendingAck quá hạn (3.5 FLOP) không được gửi đi vì không khớp khoản giữ / hết lượt thử.
    extra = {}
    if chain_rows:
        skip = set(g.get("done") or []) | set(g.get("chain_closed") or [])
        by_id = {str(p.get("channel") or "").lower(): p for p in g["pending"]}
        for r in chain_rows:
            cid = str(r.get("channelId") or "").lower()
            if not _CHANNEL_RE.match(cid) or _short(cid) in skip or cid in to_recover:
                continue
            p = by_id.get(cid)
            if p is not None and (p.get("chain_final") or now - int(p.get("rec_at") or 0) < RECOVER_RETRY_SEC):
                continue
            if p is None:
                extra[cid] = r
            to_recover.append(cid)
        # Kênh chỉ chain biết đi TRƯỚC: chúng chỉ có ở lượt quét chain (mỗi CHAIN_SCAN_SEC); kênh đang theo dõi thì lượt
        # nào cũng được thử lại.
        to_recover = [c for c in to_recover if c in extra] + [c for c in to_recover if c not in extra]
    # Phí hoàn đắt hơn escrow lấy về (hệ số phí cao): hoãn kênh đó, lượt sau (phí thấp) thử lại.
    if to_recover and fee_fn is not None:
        try:
            fr = fee_fn()
            fr = Decimal(str(fr)) if fr is not None else None
        except Exception:
            fr = None
        if fr is not None and fr.is_finite() and fr > 0:
            rfee = fr / fee_per_mult() * REFUND_PER_MULT       # hệ số phí x phí hoàn mỗi đơn vị
            esc_of = {}
            for p in g["pending"]:
                try:
                    esc_of[str(p.get("channel") or "").lower()] = Decimal(str(p.get("max_flop") or p.get("escrow")))
                except (ArithmeticError, ValueError, TypeError):
                    pass
            for cid, r in extra.items():
                try:
                    esc_of.setdefault(cid, _flop(r.get("escrow")))
                except (ArithmeticError, ValueError, TypeError):
                    pass
            held = [c for c in to_recover
                    if esc_of.get(str(c).lower()) is not None and esc_of[str(c).lower()] < rfee * RECOVER_MIN_GAIN]
            if held:
                out["recover_held"] = len(held)
                log(f"[direct] hoãn lấy lại escrow {len(held)} kênh — phí hoàn ~{rfee:.3f} FLOP (hệ số phí đang cao) "
                    f"quá đắt so với escrow (cần escrow >= {_flop_str((rfee * RECOVER_MIN_GAIN).quantize(Decimal('0.01')))}"
                    " FLOP); thử lại khi phí xuống")
                to_recover = [c for c in to_recover if c not in held]
    # Lấy lại escrow theo lô VỪA thời gian còn lại của lượt (mỗi kênh ~90 s + 150 s khởi động), không phải cả lô hoặc
    # không gì: trước đây điều kiện tính cho cả 8 kênh (870 s) mà bước này chạy khi lượt đã đi ~380/1020 s -> 7 kênh
    # PendingAck quá hạn bị bỏ qua MỖI lượt, không một dòng log (30/11).
    if to_recover and deadline is not None:
        fit = int((deadline - clock() - 150) // 90)
        if fit < min(8, len(to_recover)):
            log(f"[direct] lấy lại escrow {max(0, fit)}/{len(to_recover)} kênh lượt này — không đủ thời gian của lượt "
                "cho cả lô, phần còn lại lượt sau")
        to_recover = to_recover[:max(0, fit)]
    if to_recover:
        why = ""
        if rpc_ready_fn is not None:
            try:
                why = rpc_ready_fn()
            except Exception as e:
                why = f"không kiểm được RPC ({type(e).__name__})"
        if why:
            log(f"[direct] chưa lấy lại escrow {len(to_recover)} kênh — RPC chưa sẵn sàng để ký ({why})")
        else:
            results = recover_channels(to_recover[:8], wkey=wkey, addr=addr, network=network, runner=runner, log=log)
            closed = set()
            for p in g["pending"]:
                r = results.get(str(p.get("channel") or "").lower())
                if not r:
                    continue
                p["rec_at"] = now
                act = r.get("action")
                if r.get("ok") is True and r.get("tx"):
                    p["rec_tx"] = str(r["tx"])[:80]
                    p["rec_tries"] = int(p.get("rec_tries") or 0) + 1
                    try:
                        back = int(str(r.get("refunded") or "0"))
                    except ValueError:
                        back = 0
                    if back > 0 and act == "expire":
                        # expireForceOpen: miner CHƯA TỪNG xác nhận kênh -> không ai được trả, chain hoàn ĐỦ escrow (SDK trả
                        # số hoàn từ sự kiện). Xong ngay — gỡ chặn miner, trả phần trần ngày — không chờ explorer (explorer
                        # sập thì chờ mãi, ví cạn dần). `timeout` (kênh Open: miner có thể đã làm một phần) vẫn chờ explorer.
                        _close_refunded(g, ms, p, now, _flop(back))
                        closed.add(p["channel"])
                        log(f"[direct] đã gửi {'timeout' if act == 'timeout' else 'expireForceOpen'} cho kênh "
                            f"{p['channel'][:12]}… (tx {p['rec_tx'][:12]}…) — chain hoàn {float(_flop(back)):.6g} FLOP "
                            "về ví")
                        continue
                    log(f"[direct] đã gửi {'timeout' if act == 'timeout' else 'expireForceOpen'} cho kênh "
                        f"{p['channel'][:12]}… (tx {p['rec_tx'][:12]}…) — escrow về ví, chờ explorer ghi nhận")
                elif r.get("ok") is False:
                    p["rec_tries"] = int(p.get("rec_tries") or 0) + 1
                    log(f"[direct] lấy lại escrow kênh {p['channel'][:12]}… lỗi ({act}): {str(r.get('error'))[:160]}")
                    if p["rec_tries"] >= RECOVER_MAX_TRIES:
                        alert(f"⚠️ FLOP direct: lấy lại escrow kênh {p['channel'][:18]}… thất bại {p['rec_tries']} lần "
                              f"({str(r.get('error'))[:100]}) — FLOP còn khoá; kiểm tay.")
                elif act == "none" and p.get("error") and now - int(p.get("ts") or now) >= RECOVER_AFTER_SEC:
                    # Chain (block đã chốt) KHÔNG có kênh này sau ≥ RECOVER_AFTER_SEC: giao dịch mở chưa từng vào chain
                    # ("open submission outcome unknown"). Không khoá đồng nào -> bỏ theo dõi, gỡ chặn miner, trả phần
                    # trần ngày. Trước đây nằm chờ MISSING_DROP_SEC (48 giờ) và chặn miner suốt thời gian đó (30/11
                    # 5FhWcieM, kênh 0x940f3e1f…).
                    _release_session_hold(ms, p)
                    _mark_done(g, p["channel"])
                    closed.add(p["channel"])
                    st_s = dict(g.get("stats") or {})
                    st_s["never_opened"] = int(st_s.get("never_opened") or 0) + 1
                    g["stats"] = st_s
                    today = time.strftime("%Y-%m-%d", time.gmtime(now))
                    dd = g.get("day") if isinstance(g.get("day"), dict) else {}
                    if (p.get("max_flop") and dd.get("day") == today
                            and time.strftime("%Y-%m-%d", time.gmtime(int(p.get("ts") or 0))) == today):
                        g["day"] = {"day": today, "escrow": round(max(0.0, float(dd.get("escrow") or 0)
                                                                      - float(p["max_flop"])), 9)}
                    log(f"[direct] kênh {p['channel'][:12]}… không có trên chain — giao dịch mở chưa vào chain, bỏ theo "
                        f"dõi, gỡ chặn miner {str(p.get('miner') or '')[:8]}…")
                else:
                    if act in ("closed", "none"):
                        p["chain_final"] = now     # đã đóng (trả hay hoàn: explorer phân xử) — khỏi đọc chain lại
                    log(f"[direct] kênh {p['channel'][:12]}… trên chain: {r.get('state')} ({act})")
            if closed:
                g["pending"] = [p for p in g["pending"] if p.get("channel") not in closed]
            for cid, row in extra.items():
                r = results.get(cid)
                if not r:
                    continue
                act = r.get("action")
                try:
                    back = int(str(r.get("refunded") or "0"))
                except ValueError:
                    back = 0
                try:
                    opened = int(row.get("openedAt") or 0) // 1000
                except (TypeError, ValueError):
                    opened = 0
                rec = {"channel": cid, "ts": opened or now, "network": network, "miner": str(row.get("miner") or ""),
                       "error": "kênh của ví tìm qua chain (explorer sập)"}
                esc = _flop(row.get("escrow"))
                if esc:
                    rec["max_flop"] = _flop_str(esc)
                if r.get("ok") is True and r.get("tx") and back > 0 and act == "expire":
                    _close_refunded(g, ms, rec, now, _flop(back))
                    log(f"[direct] đã gửi expireForceOpen cho kênh {cid[:12]}… (tx {str(r['tx'])[:12]}…) — chain hoàn "
                        f"{float(_flop(back)):.6g} FLOP về ví")
                elif r.get("ok") is True and r.get("tx"):
                    # timeout (kênh Open: miner có thể đã làm một phần): theo dõi để explorer phân xử khi sống lại.
                    g["pending"].append({**rec, "rec_tx": str(r["tx"])[:80], "rec_at": now, "rec_tries": 1})
                    log(f"[direct] đã gửi {act} cho kênh {cid[:12]}… (tx {str(r['tx'])[:12]}…) — chờ explorer ghi nhận")
                elif r.get("ok") is False:
                    log(f"[direct] lấy lại escrow kênh {cid[:12]}… lỗi ({act}): {str(r.get('error'))[:160]}")
                elif act in ("closed", "none", "foreign"):
                    # Đã đóng (trả hay hoàn: explorer/quét mất dấu phân xử) hoặc không phải của ví: khỏi gửi lại mỗi lần quét.
                    g["chain_closed"] = ([c for c in (g.get("chain_closed") or []) if c != _short(cid)]
                                         + [_short(cid)])[-DONE_KEEP:]
    if not enabled():
        return done("off", reason="đã tắt — chỉ đối soát kênh còn chờ")
    cfg, errs = config()
    if errs:
        return done("unconfigured", reason="; ".join(errs)[:300])
    deny_all = [d.strip() for d in list(deny or ()) + _env("FLOP_DIRECT_DENY_MINERS").split(",")
                if d.strip() and fg.account_pubkey(d.strip()) is not None]
    miners, refused = [], []
    for m in cfg["miners"]:
        if fg.same_account(m["miner"], addr):
            refused.append("miner là chính ví agent — tự giao dịch không được tính")
        elif any(fg.same_account(d, m["miner"]) for d in deny_all):
            refused.append("miner nằm trong danh sách chặn (independent demand only)")
        else:
            miners.append(m)
    if not miners:
        return done("refused", reason="; ".join(dict.fromkeys(refused))[:300])

    def mstate(m):
        return ms.setdefault(_mkey(m["miner"]), {})


    if forget_channels(g, ms, now=now, fetch_channel=fetch_channel, log=log):
        g["miners"] = ms
        out["forgotten"] = True
    if release_unknown_holds(g, ms, now=now, addr=addr, nonce_fn=nonce_fn, log=log):
        g["miners"] = ms

    # 2) Chốt chung.
    if int(g.get("unknown_until") or 0) > now:                      # bản cũ: giữ chung
        return done("hold_unknown", reason="lượt trước không rõ kết quả — chờ đối soát trước khi mở kênh mới")
    if int(g.get("wait_until") or 0) > now:
        return done("backoff", reason=f"nghỉ tới {g['wait_until']} ({g.get('wait_why', '')})")
    if breaker_check(g, now, alert, log):                            # kênh bị hoàn lúc đối soát cũng tính
        return done("fail_breaker", reason=str((g.get("fail_run") or {}).get("last") or "") or None)
    if not plist:
        return done("unconfigured", reason="chưa có đề bài (FLOP_GATEWAY_PROMPTS / FLOP_KIBBLE_REQUEST_QUESTIONS)")
    waiting_index = [p for p in keep if not p.get("error")]
    if len(waiting_index) >= cfg["max_pending"]:
        return done("pending", reason=(f"{len(waiting_index)} kênh chờ explorer ghi nhận (>= FLOP_DIRECT_MAX_PENDING) "
                                       "— không mở thêm"))

    _health = {}
    _explorer = {"down": False}

    def health(m):
        """("ok"|"stale"|"new"|"unknown", số PAID gần đây, giờ PAID mới nhất) — đọc explorer MỘT lần mỗi miner mỗi lượt."""
        k = _mkey(m["miner"])
        if k not in _health:
            if miner_channels_fn is None or not _health_on():
                _health[k] = ("unknown", 0, None, None)
            else:
                rows, err = None, ""
                if not _explorer["down"]:
                    try:
                        rows = miner_channels_fn(m["miner"])
                    except Exception as e:
                        err = type(e).__name__
                        _explorer["down"] = True
                if rows is not None:
                    _health[k] = miner_health(rows, now) + (latest_outcome_paid(rows, now),)
                    mstate(m)["health"] = list(_health[k]) + [int(now)]
                    cap = cfg.get("max_flop") or cfg.get("escrow_cap")
                    mstate(m)["rate"] = list(miner_paid_rate(rows, now, cap)) + [int(now)]
                    fl = paid_escrow_floor(rows)
                    if fl is not None:
                        mstate(m)["floor"] = [float(fl), int(now)]
                else:
                    _health[k] = cached_health(mstate(m).get("health"), now)
                    why = f"lỗi ({err})" if err else "bỏ qua (explorer đang lỗi)"
                    log(f"[direct] đọc kênh của miner {m['miner'][:8]}… {why} — "
                        + (f"dùng sức khoẻ đã lưu: {_health[k][0]}" if _health[k][0] != "unknown"
                           else "không có sức khoẻ đã lưu, không chấm"))
        return _health[k]

    def blocked(m):
        """Lý do miner này không dùng được ở lượt này, hoặc ''."""
        st = mstate(m)
        if int(st.get("unknown_until") or 0) > now:
            return "hold_unknown"
        if any(p.get("error") and fg.same_account(p.get("miner") or "", m["miner"]) for p in g["pending"]):
            return "pending"
        if int(st.get("wait_until") or 0) > now:
            return "backoff"
        h = health(m)
        if h[0] == "stale" and now - int(st.get("probe_at") or 0) < STALE_PROBE_SEC:
            return "stale"
        if forced and not proven(m):
            return "forced_unproven"
        return ""

    def escrow_floor(m):
        """Escrow nhỏ nhất miner này từng nhận PAID (đọc lượt này, hoặc đã lưu trong HEALTH_CACHE_SEC), hoặc None."""
        health(m)
        f = mstate(m).get("floor")
        try:
            v, at = Decimal(str(f[0])), int(f[1])
        except (TypeError, ValueError, IndexError, ArithmeticError):
            return None
        return v if v.is_finite() and v > 0 and 0 <= now - at <= HEALTH_CACHE_SEC else None

    def proven(m):
        """Miner đáng tin để ÉP mở lúc phí cao: kênh gần nhất của nó trên explorer là PAID và ví chưa hỏng liên tiếp với
        nó; explorer sập (không chấm được) thì chỉ miner vừa xong việc với chính ví. 05/12 bản fork ép mở ở phí ~5 FLOP,
        miner không xác nhận: mất phí mở, escrow khoá chờ hoàn (phí hoàn còn đắt hơn)."""
        st = mstate(m)
        if int(st.get("fail_streak") or 0):
            return False
        h = health(m)
        if h[0] == "ok":
            return h[3] is True
        if h[0] == "unknown":
            return own_history_rank(st, now) == 0
        return False

    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    ds = g.get("day") if isinstance(g.get("day"), dict) and g["day"].get("day") == day else {"day": day, "escrow": 0.0}
    limit, paced = pace_limit(cfg, now, salt=addr)
    # Khi nhịp đang giới hạn: đợi tích đủ ~một phần giờ (trần/24, ≤ trần phiên) rồi mới mở, kẻo mỗi lượt 5 phút
    # mở một phiên vụn. Hết cửa sổ thì không còn ngưỡng này: phần còn thiếu thu phiên cho vừa.
    chunk = min(float(cfg["escrow_cap"]), float(cfg["per_day"]) / 24) if paced else 0.0
    cap_kind = "paced" if paced else "daily_cap"

    def cap_reason():
        if paced:
            return (f"trải đều: đến giờ này được cam kết {limit:.4g}/{cfg['per_day']:g} FLOP, đã cam kết "
                    f"{float(ds['escrow']):.4g} — lượt sau tiếp")
        return f"đã cam kết {float(ds['escrow']):.4g} FLOP hôm nay, trần {cfg['per_day']:g}"

    # Trần CHUNG mỗi ngày của cả hai đường mua (gateway + trực tiếp): caller trả số FLOP còn được cam kết lúc ĐẦU lượt
    # (đã trừ phần đường kia và phần đường này đã cam kết). Trong lượt, trừ dần escrow vừa giữ.
    try:
        room0 = spend_room() if spend_room is not None else None
        room0 = Decimal(str(room0)) if room0 is not None else None
    except Exception as e:
        room0 = Decimal(0)                                  # không tính được hạn mức chung -> an toàn: không mở phiên
        log(f"[direct] không tính được trần chi chung ({type(e).__name__}) — không mở phiên lượt này")
    esc0 = Decimal(str(ds["escrow"]))

    def combined_left():
        if room0 is None:
            return None
        return room0 - (Decimal(str(ds["escrow"])) - esc0)

    def combined_reason():
        return (f"chạm trần chi chung mỗi ngày (FLOP_MAX_SPEND_PER_DAY, cả gateway lẫn mua trực tiếp): còn "
                f"{_flop_str(max(Decimal(0), combined_left()))} FLOP")

    bal = {"read": False, "avail": None, "fee": Decimal(0)}  # số dư đọc MỘT lần mỗi lượt, trừ dần escrow đã đưa CLI

    def avail():
        if not bal["read"]:
            bal["read"] = True
            if balance_fn is not None:
                try:
                    b = balance_fn(addr)
                    if b is not None:
                        bal["avail"] = Decimal(str(b)) - cfg["fee_reserve"] - bal["fee"]
                        out["balance"] = float(b)
                except Exception as e:
                    log(f"[direct] đọc số dư ví lỗi ({type(e).__name__}) — không thu escrow theo số dư lượt này")
        return bal["avail"]

    def low_reason(need):
        kept = cfg["fee_reserve"] + bal["fee"]
        return (f"số dư khả dụng {_flop_str(max(Decimal(0), avail()))} FLOP (đã chừa {_flop_str(kept.quantize(Decimal('0.0001')))} "
                f"phí) < {_flop_str(Decimal(str(need)))} FLOP cần cho một phiên")

    offer_cache = {}
    rpc_checked = rpc_ready_fn is None
    work, password, ks = None, None, None
    last = ("idle", "")                                               # (kết quả, lý do) của lần thử cuối
    start = int(g.get("miner_idx") or 0)
    tried = 0
    # Chưa tới hạn mức (nhịp rải đều / trần ngày) thì không phiên nào mở được: dừng NGAY, trước khi đọc explorer chấm sức
    # khoẻ từng miner. Trước đây lượt "paced" (phần lớn các lượt) vẫn đọc kênh của mọi miner (7 miner x tới 3 lần thử khi
    # explorer 503) chỉ để rồi dừng ở chốt hạn mức. Ngưỡng khớp đúng chốt trong vòng lặp: escrow cố định (đường force có
    # FLOP_DIRECT_MAX_FLOP) cần đủ cả phiên; escrow theo offer cần ít nhất `chunk` khi đang rải đều.
    if cfg["per_day"] > 0:
        fixed = cfg.get("max_flop") is not None and cfg.get("via") != "offer"
        # Escrow cố định (đường force/auto) được thu cho vừa phần trần còn lại: chỉ cần chỗ cho phiên tối thiểu.
        need = float(min(Decimal(str(cfg["max_flop"])), MIN_FIT_ESCROW)) if fixed else (chunk if paced else 0.0)
        room = float(limit) - float(ds["escrow"])
        if room <= 0 or room + 1e-9 < need:
            return done(cap_kind, reason=cap_reason())

    # Phí mạng: đọc MỘT lần mỗi lượt (trước khi đọc số dư, để escrow chừa đủ phí).
    fee_est = None
    recheck_fw = None          # mở vì phí THẤP (không phải ép sau giờ chờ): đọc lại phí ngay trước khi gọi CLI
    jump_fw = None             # mở dù phí cao (ép sau giờ chờ / tắt chốt): đọc lại phí, nhảy quá biên chừa phí thì bỏ lượt
    forced = False             # ép mở lúc phí cao: chỉ dùng miner vừa trả PAID (phiên hỏng lúc này mất phí mở + phí hoàn)
    watch_mode = False         # phí cao lúc đầu lượt, đang canh: chỉ mở khi đọc được phí <= trần ngay trước CLI
    watch_s = 0
    stuck_forced = False
    if fee_fn is not None:
        try:
            fee_est = fee_fn()
            fee_est = Decimal(str(fee_est)) if fee_est is not None else None
        except Exception:
            fee_est = None
        if fee_est is not None and (not fee_est.is_finite() or fee_est < 0):
            fee_est = None
        fl = g.get("fee_last") if isinstance(g.get("fee_last"), dict) else {}
        if fee_est is not None:
            g["fee_last"] = {"v": float(fee_est), "ts": now}
        elif fl.get("v") is not None and 0 <= now - int(fl.get("ts") or 0) <= FEE_LAST_MAX_AGE_SEC:
            # RPC lỗi lượt này: dùng số đọc gần nhất thay vì coi như phí 0 (escrow 10 + phí thật -> thiếu tiền trả phí).
            fee_est = Decimal(str(fl["v"]))
    if fee_est is not None:
        rr_ratio = refund_reserve_ratio()
        bal["fee"] = fee_est * FEE_SAFETY + fee_est * rr_ratio   # phí mở + phí hoàn nếu hỏng
        if rr_ratio != REFUND_FEE_RATIO * REFUND_SAFETY:
            out["refund_reserve"] = float(rr_ratio)
        out["fee_est"] = float(fee_est)
        fmax, wait_max = fee_gate_cfg()
        av0 = avail()
        # "Có tiền để chi" xét số dư TRƯỚC phí: phí cao làm phần khả dụng âm KHÔNG phải ví trống — đồng hồ chờ phải
        # chạy từ lúc faucet về, không phải từ lúc phí hạ xuống mức mở được.
        raw = None if av0 is None else av0 + bal["fee"]
        if raw is not None and raw < MIN_FIT_ESCROW:
            g.pop("fee_wait", None)               # chưa có tiền để chi: giờ chờ tính lại từ khi faucet về
        else:
            # CHU KỲ faucet = từ lúc ví có tiền (lượt đầu thấy đủ tiền, hoặc tiền mới về sau khi chu kỳ trước đã chi)
            # tới lượt kế tiếp như thế. Mốc `since` giữ SUỐT chu kỳ — kể cả khi đã mở phiên: phiên rồi bị HOÀN thì đồng
            # hồ chờ không tính lại từ lúc hoàn (05/12: ép mở lúc 12h hỏng, hoàn -> ép lại lúc ~24h, sau giờ faucet).
            fw = g.get("fee_wait") if isinstance(g.get("fee_wait"), dict) else {}
            since = int(fw.get("since") or now)
            try:
                prev_raw = Decimal(str(fw["raw"])) if fw.get("raw") is not None else None
            except (ArithmeticError, ValueError, TypeError):
                prev_raw = None
            # Đã có chi TÍNH ĐƯỢC (PAID, hoặc phiên CLI xong còn chờ đối soát) kể từ mốc chu kỳ: không ép mở phần dư
            # lúc phí cao, không báo fee_stuck — chỉ mở khi phí xuống thấp.
            recent_ok = cycle_spent(g, ms, now, now - since + 1)
            # Chu kỳ đã chi mà tiền MỚI về (faucet cấp lại): chu kỳ mới, đồng hồ chờ tính từ bây giờ. Escrow hoàn trong
            # chu kỳ CHƯA chi không mở chu kỳ mới (vẫn phải chi trước lượt faucet sau).
            if recent_ok and raw is not None and prev_raw is not None and raw >= prev_raw + NEW_FUNDS_FLOP:
                since, recent_ok = now, False
            high = fmax > 0 and fee_est > fmax
            fw_new = {"since": since, "raw": float(raw) if raw is not None else fw.get("raw")}
            g["fee_wait"] = dict(fw_new, fee=float(fee_est))
            # Đã chi mà quá lâu không có tiền mới: faucet không cấp lại (claim lỗi / bị từ chối) — watchdog phải báo.
            late = recent_ok and now - since >= FAUCET_LATE_SEC
            late_reason = (f"chu kỳ faucet bắt đầu {(now - since) // 3600}h trước, đã chi, chưa thấy faucet cấp lại "
                           "— kiểm tác vụ nhận faucet")
            watch_s = fee_watch_sec() if fmax > 0 and fee_fn is not None else 0
            if high and (now - since < wait_max or recent_ok) and watch_s > 0 and raw is not None and not late:
                # Canh phí: escrow chừa phí theo TRẦN (chỉ mở khi phí <= trần), đi tiếp tới ngay trước CLI rồi đọc dồn.
                watch_mode, high = True, False
                bal["fee"] = fmax * FEE_SAFETY + fmax * rr_ratio
                bal["avail"] = raw - bal["fee"]
                av0 = bal["avail"]
                out["fee_watch"] = {"basis": float(fmax)}
            if high and (now - since < wait_max or recent_ok):
                left_h = (wait_max - (now - since)) / 3600
                if late:
                    return done("faucet_late", reason=late_reason)
                return done("fee_wait", reason=(f"phí mở kênh ~{fee_est:.3f} FLOP > {_flop_str(fmax)} — chờ phí thấp "
                                                + ("(đã chi trong chu kỳ faucet này)" if recent_ok
                                                   else f"(còn tối đa {max(0.0, left_h):.1f}h rồi mở luôn)")))
            if av0 is not None and av0 < MIN_FIT_ESCROW:
                # Có tiền nhưng chừa phí mở + phí hoàn xong không còn đủ một phiên: chờ phí xuống (hệ số dao động
                # mạnh từng phút), KHÔNG báo "hết tiền" — trừ khi đã kẹt quá FEE_STUCK_SEC mà chu kỳ chưa có chi
                # (faucet sắp/đã không cấp lại): fee_stuck, watchdog báo.
                if late:
                    return done("faucet_late", reason=late_reason)
                stuck = now - since >= FEE_STUCK_SEC and not recent_ok
                return done("fee_stuck" if stuck else "fee_wait", reason=(f"phí mở kênh ~{(fmax if watch_mode else fee_est):.3f} FLOP: chừa phí mở + phí hoàn thì "
                                                f"{_flop_str(max(Decimal(0), raw).quantize(Decimal('0.01')))} FLOP "
                                                "không còn đủ một phiên — chờ phí xuống"))
            if high:
                log(f"[direct] phí mở kênh ~{fee_est:.3f} FLOP vẫn cao sau {(now - since) // 3600}h chờ — mở luôn "
                    "(faucet chỉ cấp lại khi ví đã chi)")
                forced = True
                stuck_forced = now - since >= FEE_STUCK_SEC
            if fmax > 0 and not high:
                recheck_fw = fw_new
            else:
                jump_fw = fw_new

    # Thứ tự thử: xoay vòng như cũ, rồi xếp ỔN ĐỊNH theo sức khoẻ — đang trả > chưa rõ/mới > ngừng trả; trong nhóm "đang
    # trả", miner có kênh PAID GẦN NHẤT đứng trước. Xếp theo SỐ kênh PAID trong 3 giờ (trước đây) để miner chạy nhiều mà
    # vừa hỏng đứng đầu suốt 3 giờ (27/11: 5FJ34C7r 21 PAID, chết từ 17:30Z, vẫn được thử trước 5FZAzdnV đang trả đều);
    # thất bại force-open của chính ví không hiện trên explorer nên luật "đang hỏng" không bắt được trường hợp này.
    # Chỉ đọc explorer khi còn ít nhất 2 miner (một miner thì thứ tự không đổi; bỏ qua do "stale" vẫn xét trong blocked).
    rr = [miners[(start + j) % len(miners)] for j in range(len(miners))]
    if len(rr) > 1 and miner_channels_fn is not None and _health_on():
        _rank = {"ok": 0, "unknown": 1, "new": 1, "stale": 2}
        def _tier(st_m):
            # Tỉ lệ PAID đã lưu (đọc lượt này, hoặc lượt trước khi explorer sập, còn trong HEALTH_CACHE_SEC), trộn với
            # kết cục của chính ví (OWN_WEIGHT).
            r = st_m.get("rate")
            try:
                fresh = 0 <= now - int(r[2]) <= HEALTH_CACHE_SEC
            except (TypeError, ValueError, IndexError):
                fresh = False
            net = rate_tier(r) if fresh else 5
            own = rate_tier(own_rate(st_m, now))
            return round((1 - OWN_WEIGHT) * net + OWN_WEIGHT * own, 2)

        _status = {}

        def _bad(m):
            # Trạng thái explorer của miner, MỘT lần mỗi lượt; explorer sập thì không chấm.
            k = _mkey(m["miner"])
            if k not in _status:
                info = None
                if miner_info_fn is not None and not _explorer["down"]:
                    try:
                        info = miner_info_fn(m["miner"])
                    except Exception:
                        info = None
                _status[k] = miner_status_bad(info)
                if _status[k]:
                    log(f"[direct] miner {m['miner'][:8]}… trên explorer: {_status[k]} — xếp cuối")
            return _status[k]

        def _order(m):
            h = health(m)
            st_m = mstate(m)
            if _bad(m):
                return (3, 1, 0, int(st_m.get("last_used") or 0))
            if h[0] == "ok" and h[3] is True and not int(st_m.get("fail_streak") or 0):
                # khoẻ: tỉ lệ PAID cao trước; cùng bậc thì lần lượt, lâu chưa dùng trước
                return (0, 0, -_tier(st_m), int(st_m.get("last_used") or 0))
            if h[0] == "unknown":                                       # explorer sập, không có sức khoẻ đã lưu
                own = own_history_rank(st_m, now)
                if own == 0:                                            # vừa xong với ví: luân phiên như miner khoẻ
                    return (0, 0, -_tier(st_m), int(st_m.get("last_used") or 0))
                return (own, 1, -int(st_m.get("own_ok") or 0), 0)
            return (_rank.get(h[0], 1), 1, -(h[2] or 0), -h[1])
        rr.sort(key=_order)
    dirty = False                                                     # có kết quả phiên chưa lưu xuống đĩa

    def save():
        """Đẩy trạng thái hiện tại cho caller lưu (checkpoint). Lỗi lưu không được làm hỏng lượt."""
        g["miners"] = ms
        state[KEY] = g
        if checkpoint is None:
            return
        try:
            checkpoint()
        except Exception as e:
            log(f"[direct] ⚠️ không lưu được mốc phiên ({type(e).__name__}: {str(e)[:80]})")

    try:
        while out["opened"] < cfg["per_run"] and tried < len(miners) * cfg["per_run"]:
            if dirty:
                save()                                                # kết quả phiên trước (kênh mới) xuống đĩa
                dirty = False
            if deadline is not None and clock() + cfg["timeout"] + 30 > deadline:
                last = ("run_budget", "không đủ thời gian của lượt cho thêm một phiên (CLI có thể chờ hạn on-chain)")
                break
            pick = None
            for i in range(len(miners)):
                m = rr[(tried + i) % len(rr)]
                why = blocked(m)
                if not why:
                    pick = m
                    tried += i + 1
                    break
                last = (why, f"miner {m['miner'][:8]}…: {why}")
            if pick is None:
                if forced and any(blocked(x) == "forced_unproven" for x in miners):
                    last = ("fee_stuck" if stuck_forced else "fee_wait",
                            f"phí mở kênh ~{fee_est:.3f} FLOP vẫn cao — chỉ ép mở với miner vừa trả PAID, lượt này "
                            "không có miner nào như vậy; chờ lượt sau")
                break
            m, st = pick, mstate(pick)
            if ready_fn is not None and m.get("endpoint"):
                try:
                    nr = ready_fn(m)
                except Exception as e:
                    nr = f"kiểm sẵn sàng lỗi ({type(e).__name__})"
                if nr:
                    st.update(wait_until=now + NOT_READY_BACKOFF_SEC, wait_why="not ready")
                    log(f"[direct] bỏ qua miner {m['miner'][:8]}… — {nr}; thử miner khác, kiểm lại sau "
                        f"{NOT_READY_BACKOFF_SEC // 60} phút")
                    last = ("not_ready", f"miner {m['miner'][:8]}…: {nr}")
                    continue
            # Escrow: cố định (FLOP_DIRECT_MAX_FLOP) hoặc theo offer miner công bố. Chế độ offer mà miner không có
            # offer -> không gọi CLI (khỏi kéo image + mở kết nối chain chỉ để nhận "no live signed offer").
            max_flop, tokens, plan = cfg["max_flop"], cfg["max_tokens"], None
            offer_ok = False                               # escrow đã khớp minEscrow của offer miner KÝ: miner tự xác nhận
            rpc_s = rpc_timeout_ms() // 1000               # CLI chờ kết nối RPC chừng này TRƯỚC khi làm gì on-chain
            sess_timeout = cfg["timeout"] + rpc_s
            prompt_i = plist[int(g.get("prompt_idx") or 0) % len(plist)]
            if cfg.get("max_duration"):
                # CLI phải sống quá thời hạn kênh: SDK chỉ thu hồi escrow của kênh hỏng SAU openedAt + maxDuration.
                sess_timeout = max(sess_timeout, int(cfg["max_duration"]) + MAXDUR_MARGIN_SEC + rpc_s)
            if offers_fn is not None and (max_flop is None or cfg["via"] == "offer"):
                k = _mkey(m["miner"])
                if k not in offer_cache:
                    try:
                        offer_cache[k] = ("ok", offers_fn(m["miner"], m["model_hash"]))
                    except Exception as e:
                        offer_cache[k] = ("err", type(e).__name__)
                kind, rows = offer_cache[k]
                if kind == "err":
                    st.update(wait_until=now + 900, wait_why="offer lookup")
                    last = ("offer_lookup_error", f"không đọc được session-offers ({rows})")
                    continue
                info, why = pick_offer(rows, m["miner"], m["model_hash"])
                if info is None:
                    st.update(wait_until=now + ERROR_BACKOFF_SEC, wait_why="no offer")
                    last = ("no_offer", why)
                    continue
                if info["max_duration"]:
                    sess_timeout = max(sess_timeout, int(info["max_duration"]) + MAXDUR_MARGIN_SEC + rpc_s)
                esc = _flop_str(info["min_escrow"])
                offer_ok = True
                if max_flop is None:
                    # Định cỡ theo việc thật: GFLOP/token (đã học, hoặc suy từ cỡ model), công suất miner, giá.
                    mh = info["model_hash"]
                    learned = (g.get("gnpt") or {}).get(mh)
                    size = model_size_b(m["model"])
                    gnpt = float(learned) if isinstance(learned, (int, float)) and learned > 0 else (
                        2.0 * size if size else DEFAULT_GN_PER_TOKEN)
                    cap = st.get("cap")
                    if not cap and miner_cap_fn is not None:
                        try:
                            cap = miner_cap_fn(m["miner"])
                        except Exception:
                            cap = None
                        if cap:
                            st["cap"] = float(cap)
                    price = cfg["price"]
                    if price is None and price_fn is not None:
                        try:
                            price = price_fn(mh)
                        except Exception:
                            price = None
                    if info["min_escrow"] > cfg["escrow_cap"]:
                        st.update(wait_until=now + ERROR_BACKOFF_SEC, wait_why="offer above cap")
                        last = ("no_offer", f"minEscrow của offer {_flop_str(info['min_escrow'])} FLOP > trần "
                                            f"{_flop_str(cfg['escrow_cap'])} (FLOP_DIRECT_ESCROW_CAP)")
                        continue
                    # Phần trần NGÀY còn lại cũng là trần của phiên này: thu phiên cho vừa thay vì bỏ hẳn.
                    cap_eff, limiter = cfg["escrow_cap"], None
                    if cfg["per_day"] > 0:
                        left = Decimal(str(limit)) - Decimal(str(ds["escrow"]))
                        if left <= 0 or (paced and float(left) < chunk):
                            last = (cap_kind, cap_reason())
                            break
                        if left < cap_eff:
                            cap_eff, limiter = left, cap_kind
                    # Trần CHUNG cả hai đường mua (FLOP_MAX_SPEND_PER_DAY, caller tính): cũng thu phiên cho vừa.
                    left_c = combined_left()
                    if left_c is not None:
                        if left_c <= 0:
                            last = ("daily_cap", combined_reason())
                            break
                        if left_c < cap_eff:
                            cap_eff, limiter = left_c, "combined"
                    # Số dư ví cũng vậy: chi hết phần đang có bằng một phiên nhỏ hơn, không gọi CLI để nhận lỗi thiếu tiền.
                    av = avail()
                    if av is not None:
                        if av <= 0 or av < info["min_escrow"]:
                            last = ("low_balance", low_reason(info["min_escrow"]))
                            break
                        if av < cap_eff:
                            cap_eff, limiter = av, "low_balance"
                    plan, why = plan_session(
                        prompt=prompt_i, max_tokens=cfg["max_tokens"], gn_per_token=gnpt,
                        cap_gfs=float(cap or cfg["default_cap"]), price=Decimal(str(price or DEFAULT_PRICE_PER_GN)),
                        min_escrow=info["min_escrow"], escrow_cap=cap_eff,
                        settle_target=min(cfg["settle_target"], cfg["timeout"] - 60),
                        margin=cfg["margin"], max_duration=info["min_duration"],
                        max_overpay=cfg["max_overpay"] or None, overpay_min=cfg["overpay_min"])
                    if plan is None:
                        # Hạn mức (trần ngày / trần chung / số dư) đã thu nhỏ phiên: phiên nhỏ không vừa trần escrow, hoặc
                        # minEscrow thành "quá đắt" so với phiên nhỏ — lỗi của hạn mức, không phải của miner: không phạt
                        # miner 1 giờ, chỉ dừng lượt.
                        squeezed = limiter and ("trần" in why or "quá đắt" in why)
                        if squeezed and limiter == "low_balance":
                            last = ("low_balance", f"số dư khả dụng {_flop_str(cap_eff)} FLOP không đủ một phiên")
                            break
                        if squeezed and limiter == "combined":
                            last = ("daily_cap", f"phần trần chung còn lại ({_flop_str(cap_eff)} FLOP, "
                                                 "FLOP_MAX_SPEND_PER_DAY) không đủ một phiên")
                            break
                        if squeezed:
                            last = (cap_kind, f"phần trần {'tới giờ này' if paced else 'ngày'} còn lại "
                                              f"({_flop_str(cap_eff)} FLOP) không đủ một phiên")
                            break
                        overpriced = "quá đắt" in why
                        st.update(wait_until=now + ERROR_BACKOFF_SEC,
                                  wait_why="offer overpriced" if overpriced else "session sizing")
                        if overpriced and not st.get("overpay_alerted"):
                            st["overpay_alerted"] = now
                            alert(f"⚠️ FLOP direct: KHÔNG mua của miner {m['miner'][:8]}… — {why}. Escrow là chi phí (settle "
                                  "hợp tác trả cả escrow); nới FLOP_DIRECT_MAX_OVERPAY nếu chấp nhận giá này.")
                        last = ("no_offer", why)
                        continue
                    st.pop("overpay_alerted", None)
                    max_flop, tokens = plan["escrow"], plan["max_tokens"]
                    plan = {**plan, "model_hash": mh}
                elif Decimal(max_flop) < Decimal(esc):
                    st.update(wait_until=now + ERROR_BACKOFF_SEC, wait_why="escrow below offer")
                    last = ("no_offer", f"FLOP_DIRECT_MAX_FLOP {max_flop} < minEscrow của offer {esc} — CLI sẽ không "
                                        "khớp offer; bỏ FLOP_DIRECT_MAX_FLOP để tự lấy theo offer")
                    continue
                out["escrow"], out["escrow_src"] = max_flop, ("offer" if cfg["max_flop"] is None else "fixed")
            elif max_flop is None:
                last = ("unconfigured", "chưa có FLOP_DIRECT_MAX_FLOP và không đọc được offer để định escrow")
                break
            per_session = float(max_flop)
            if plan is None and cfg["max_flop"] is not None and cfg["via"] != "offer":
                # Escrow cố định (FLOP_DIRECT_MAX_FLOP là TRẦN): thu phiên cho vừa giới hạn chặt nhất — trần ngày còn lại,
                # trần chung, số dư sau phí — thay vì bỏ cả phiên. Dưới MIN_FIT_ESCROW thì dừng với lý do của giới hạn đó.
                fit, why = Decimal(str(max_flop)), None
                if cfg["per_day"] > 0:
                    room_d = Decimal(str(limit)) - Decimal(str(ds["escrow"]))
                    if room_d < fit:
                        fit, why = room_d, (cap_kind, cap_reason())
                left_c = combined_left()
                if left_c is not None and left_c < fit:
                    fit, why = left_c, ("daily_cap", combined_reason())
                av = avail()
                if av is not None and av < fit:
                    # Escrow cố định là TRẦN: thiếu tiền nghĩa là dưới phiên TỐI THIỂU, không phải dưới MAX_FLOP.
                    fit, why = av, ("low_balance", low_reason(min(Decimal(str(max_flop)), MIN_FIT_ESCROW)))
                if why is not None:
                    if fit < MIN_FIT_ESCROW:
                        last = why
                        break
                    max_flop = _flop_str(fit.quantize(Decimal("0.01"), rounding=ROUND_DOWN))
                    per_session = float(max_flop)
                    log(f"[direct] {'số dư sau phí' if why[0] == 'low_balance' else 'phần trần còn lại'} chỉ đủ "
                        f"escrow {max_flop} FLOP — thu phiên cho vừa")
            else:
                if cfg["per_day"] > 0 and float(ds["escrow"]) + per_session > limit + 1e-9:
                    last = (cap_kind, cap_reason())
                    break
                left_c = combined_left()
                if left_c is not None and Decimal(max_flop) > left_c:
                    last = ("daily_cap", combined_reason())
                    break
                av = avail()
                if av is not None and Decimal(max_flop) > av:
                    last = ("low_balance", low_reason(max_flop))
                    break
            # Không có offer ký (CLI ép mở): escrow dưới mức miner này từng nhận PAID thì miner có thể không xác nhận (mất
            # phí mở) — bỏ qua miner này lượt này (không phạt), thử miner khác nhận escrow nhỏ hơn. Có offer thì minEscrow
            # của offer đã là mức miner tự công bố.
            fl = None if offer_ok else escrow_floor(m)
            if fl is not None and Decimal(str(max_flop)) < fl:
                log(f"[direct] escrow {max_flop} FLOP < mức nhỏ nhất miner {m['miner'][:8]}… từng nhận PAID "
                    f"({_flop_str(fl.quantize(Decimal('0.01')))}) — bỏ qua miner này")
                last = ("below_floor", f"escrow {max_flop} FLOP nhỏ hơn mức tối thiểu miner nhận "
                                       f"(nhỏ nhất {_flop_str(fl.quantize(Decimal('0.01')))} FLOP)")
                continue
            # Lượt phải còn đủ thời gian cho CẢ thời hạn kênh (+ nạp keystore nếu chưa): bị ngắt trước khi SDK tự thu
            # hồi kênh hỏng là FLOP có thể khoá mà không ai gọi timeout.
            if deadline is not None and clock() + sess_timeout + (IMPORT_RESERVE_SEC if work is None else 0) + 30 > deadline:
                last = ("run_budget", f"không đủ thời gian của lượt cho một phiên tới {sess_timeout}s "
                                      "(thời hạn kênh của offer + biên)")
                if sess_timeout > cfg["timeout"]:
                    continue                          # offer thời hạn dài: miner khác có thể vừa
                break
            if not rpc_checked:
                rpc_checked = True
                try:
                    why = rpc_ready_fn()
                except Exception as e:
                    why = f"không kiểm được RPC ({type(e).__name__})"
                if why:
                    g.update(wait_until=now + RPC_LAG_BACKOFF_SEC, wait_why="rpc not ready")
                    log(f"[direct] RPC chưa sẵn sàng để ký — {why}; nghỉ chung {RPC_LAG_BACKOFF_SEC // 60} phút "
                        "(thử lại lượt kế tiếp)")
                    last = ("rpc_down", why)
                    break
            # Keystore tạm: nạp MỘT lần cho cả lượt.
            if work is None:
                work = tempfile.mkdtemp(prefix="flop-direct-")
                password = secrets.token_hex(24)
                actions_mask(password)
                base, ks = cli_command(work, [SECRET_ENV, PASSWORD_ENV], name=f"flop-direct-{secrets.token_hex(6)}")
                rc, so, se = runner(base + ["--output", "agent", "keys", "import", "--secret-env", SECRET_ENV,
                                            "--out", ks, "--password-env", PASSWORD_ENV, "--type", "ed25519"],
                                    {SECRET_ENV: "0x" + fg._raw_priv(wkey).hex(), PASSWORD_ENV: password}, 120)
                imported = last_json(so) or {}
                if rc != 0 or not imported.get("address"):
                    g.update(wait_until=now + ERROR_BACKOFF_SEC, wait_why="keys import")
                    last = ("error", f"keys import thất bại ({(last_json(se) or {}).get('code') or rc})")
                    break
                if not fg.same_account(imported["address"], addr):
                    g.update(wait_until=now + UNSUPPORTED_BACKOFF_SEC, wait_why="keystore address mismatch")
                    alert("⛔ FLOP direct: CLI nạp khoá ra địa chỉ KHÁC ví agent — dừng mua trực tiếp 24h, kiểm phiên bản CLI.")
                    last = ("refused", "keystore không ra đúng địa chỉ ví agent")
                    break
            env_run = {PASSWORD_ENV: password}
            if indexer_url:
                env_run["FLOP_INDEXER_URL"] = str(indexer_url).rstrip("/")
            base, ks = cli_command(work, list(env_run), name=f"flop-direct-{secrets.token_hex(6)}")
            cmd = base + ["--network", network, "--rpc-timeout", str(rpc_s * 1000), "--keystore", ks,
                          "--password-env", PASSWORD_ENV, "--output", "agent", "session", "run", "--miner", m["miner"], "--model", m["model"],
                          "--endpoint", m["endpoint"], "--prompt", prompt_i[:4000], "--max-flop", max_flop,
                          "--max-tokens", str(tokens)]
            if cfg.get("max_duration"):
                cmd += ["--max-duration", str(int(cfg["max_duration"]))]
            cmd += ["--via", cfg["via"]]
            # Hệ số phí dao động mạnh: 05/12 đo trên chain, sau lúc phí <= 0.6 thì ~60 giây sau phí trung vị đã 1.69,
            # mà giữa lần đọc ở chốt phí và lúc CLI gửi giao dịch còn chọn miner (đọc explorer, có khi cả phút) và nạp
            # khoá (kéo image). Đọc lại NGAY trước khi gọi CLI (CLI gửi giao dịch trong ~20 giây): phí đã vượt ngưỡng thì
            # bỏ lượt này, giữ nguyên đồng hồ chờ. Đọc lỗi thì dùng số đọc ở chốt (mới vài chục giây).
            if recheck_fw is not None and fee_fn is not None:
                # Canh phí (FLOP_DIRECT_FEE_WATCH_SEC): đọc dồn tới khi phí <= trần hoặc hết giờ canh — chừa đủ thời gian
                # của lượt cho cả phiên sau đó. Tắt / hết giờ ngay thì chỉ đọc một lần như cũ.
                def _read_fee():
                    try:
                        v = fee_fn()
                        v = Decimal(str(v)) if v is not None else None
                    except Exception:
                        return None
                    return v if v is not None and v.is_finite() and v >= 0 else None

                t_w = clock()
                watch_end = t_w + watch_s
                if deadline is not None:
                    watch_end = min(watch_end, deadline - sess_timeout - 30)
                if watch_mode:
                    log(f"[direct] phí mở kênh ~{fee_est:.3f} FLOP > {_flop_str(fmax)} — canh phí tối đa "
                        f"{max(0, int(watch_end - t_w))}s, chạm trần là mở")
                f2 = _read_fee()
                f_last, f_low, reads = f2, f2, int(f2 is not None)
                while (f2 is None or f2 > fmax) and clock() + FEE_WATCH_POLL_SEC <= watch_end:
                    sleep(FEE_WATCH_POLL_SEC)
                    f2 = _read_fee()
                    if f2 is not None:
                        reads += 1
                        f_last = f2
                        f_low = f2 if f_low is None else min(f_low, f2)
                if f_last is not None:
                    out["fee_recheck"] = float(f_last)
                if watch_s > 0:
                    out["fee_watch"] = dict(out.get("fee_watch") or {}, sec=int(clock() - t_w), reads=reads,
                                            low=None if f_low is None else float(f_low))
                # Đọc lỗi suốt lượt: phí ở chốt đã thấp (mở vì phí thấp) thì mở như cũ; đang canh vì phí cao thì không.
                ok = (f2 is not None and f2 <= fmax) or (f2 is None and reads == 0 and not watch_mode)
                if not ok:
                    g["fee_wait"] = dict(recheck_fw, fee=float(f_last if f_last is not None else fee_est))
                    if watch_mode or reads > 1:
                        why = (f"canh phí {int(clock() - t_w)}s ({reads} lần đọc), thấp nhất "
                               + (f"~{f_low:.3f}" if f_low is not None else "không đọc được")
                               + f" FLOP > {_flop_str(fmax)} — chờ lượt sau")
                    else:
                        why = (f"phí mở kênh vừa lên ~{f_last:.3f} FLOP > {_flop_str(fmax)} ngay trước khi mở "
                               "— chờ phí thấp lượt sau")
                    last = ("fee_wait", why)
                    break
                if watch_mode or reads > 1:
                    log(f"[direct] phí xuống ~{f2:.3f} FLOP sau {int(clock() - t_w)}s canh — mở ngay")
            if jump_fw is not None and fee_fn is not None and fee_est is not None:
                # Mở dù phí cao: CLI trả phí THẬT lúc gửi, escrow chỉ chừa phí ước tính x FEE_SAFETY. 05/12 bản fork ước
                # ~2.7 FLOP nhưng hệ số đã nhảy gần gấp đôi lúc gửi -> mất ~5 FLOP. Nhảy quá biên đó thì bỏ lượt (lượt
                # sau tính lại escrow theo phí mới); đọc lỗi thì giữ số ở chốt.
                try:
                    f2 = fee_fn()
                    f2 = Decimal(str(f2)) if f2 is not None else None
                except Exception:
                    f2 = None
                if f2 is not None and f2.is_finite() and f2 >= 0:
                    out["fee_recheck"] = float(f2)
                    if f2 > fee_est * FEE_SAFETY:
                        g["fee_wait"] = dict(jump_fw, fee=float(f2))
                        last = ("fee_wait", f"phí mở kênh vừa nhảy ~{fee_est:.3f} -> ~{f2:.3f} FLOP ngay trước khi mở, "
                                            "quá phần escrow đã chừa — bỏ lượt, tính lại lượt sau")
                        break
            hp = health(m)
            if hp[0] == "stale":
                # Chỉ tính là đã thăm dò khi THẬT SỰ gọi CLI mở phiên: dừng ở chốt trước (RPC chưa sẵn sàng, trần ngày,
                # hết giờ lượt...) mà đã ghi probe_at thì miner ngừng trả phải chờ thêm STALE_PROBE_SEC vô ích.
                st["probe_at"] = now
                last_paid = time.strftime("%d/%m %H:%MZ", time.gmtime(hp[2])) if hp[2] else "chưa từng"
                log(f"[direct] thăm dò miner {m['miner'][:8]}… (không trả tiền cho ai từ {last_paid})")
            ds = {"day": day, "escrow": round(float(ds["escrow"]) + per_session, 9)}
            g["day"] = ds
            g["last_attempt"] = now
            st["last_used"] = now
            if bal["avail"] is not None:
                bal["avail"] -= Decimal(max_flop)
            # Mốc "phiên đang chạy" + trần ngày đã giữ XUỐNG ĐĨA trước khi CLI có thể khoá escrow on-chain.
            sess_start = now + max(0, int(clock() - t0))
            pre_nonce = None
            if nonce_fn is not None:
                try:
                    pre_nonce = nonce_fn(addr)
                except Exception:
                    pre_nonce = None
            orphan_kw = {"miner": m["miner"], "start": sess_start, "span": int(sess_timeout) + MAXDUR_MARGIN_SEC}
            g["attempt"] = {"ts": sess_start, "network": network, "miner": m["miner"], "escrow": max_flop,
                            "nonce": pre_nonce if isinstance(pre_nonce, int) else None,
                            "span": orphan_kw["span"]}
            save()
            rc, so, se = runner(cmd, env_run, sess_timeout)
            g.pop("attempt", None)
            dirty = True
            # Đề đã gửi tới miner (kể cả khi kết quả không rõ / kênh lỗi): xoay sang đề khác. Trước đây chỉ xoay khi
            # thành công -> phiên sau gửi LẠI cùng đề, prompt_hash trùng trên chain (tín hiệu lặp việc).
            g["prompt_idx"] = int(g.get("prompt_idx") or 0) + 1
            if rc is None:
                log(f"[direct] phiên với miner {m['miner'][:8]}… quá {sess_timeout}s, bị ngắt — không rõ kết quả"
                    + (f" | CLI in cuối: {_tail(se) or _tail(so)}" if (se or so) else " | CLI không in gì"))
                st["unknown_until"] = now + UNKNOWN_HOLD_SEC
                _note_unknown(st, now, pre_nonce, max_flop, day)
                _mark_orphan(g, now, network, max_flop, **orphan_kw)
                alert(f"⚠️ FLOP direct: phiên với miner {m['miner'][:8]}… quá {sess_timeout}s và bị ngắt — có thể đã mở "
                      f"kênh mà không biết id. Ngừng miner này {UNKNOWN_HOLD_SEC // 3600}h; kiểm ví {addr[:8]}… trên "
                      "explorer/RPC.")
                last = ("unknown_outcome", "CLI quá giờ, không rõ kết quả")
                breaker_fail(g, m["miner"], "CLI quá giờ, không rõ kết quả", now)
                if breaker_check(g, now, alert, log):
                    last = ("fail_breaker", "CLI quá giờ, không rõ kết quả")
                    break
                continue                               # quá giờ thường do RIÊNG miner đó (không xác nhận): miner khác vẫn thử
            if rc == 0:
                res = last_json(so) or {}
                ch = str(res.get("channel") or "")
                if not _CHANNEL_RE.match(ch):
                    st["unknown_until"] = now + UNKNOWN_HOLD_SEC
                    _note_unknown(st, now, pre_nonce, max_flop, day)
                    _mark_orphan(g, now, network, max_flop, **orphan_kw)
                    alert(f"⚠️ FLOP direct: CLI báo thành công nhưng không trả id kênh hợp lệ (miner {m['miner'][:8]}…) — "
                          "ngừng miner này, kiểm tay.")
                    last = ("unknown_outcome", "thành công nhưng thiếu id kênh")
                    break
                rec = {"channel": ch, "ts": now, "network": network, "miner": m["miner"], "model": m["model"],
                       "settle_tx": str(res.get("settle_tx") or "")[:80], "max_flop": max_flop}
                if res.get("cooperative") is False:
                    rec["force"] = True              # chờ cửa sổ tranh chấp rồi tự finalize
                if plan:
                    rec.update(model_hash=plan["model_hash"], ptok=plan["ptok"], gn_est=plan["gn_est"])
                try:
                    rec["completion_tokens"] = int(str(res.get("completion_tokens")))
                except (TypeError, ValueError):
                    pass
                # Escrow đã trả (settle hợp tác trả CẢ escrow) mà không có câu trả lời: 0 token, hoặc CLI có trường
                # `reply` mà rỗng. Đếm liên tiếp theo miner; tới EMPTY_STREAK_MAX thì ngừng miner đó EMPTY_HOLD_SEC.
                if rec.get("completion_tokens") == 0 or ("reply" in res and not str(res.get("reply") or "").strip()):
                    rec["empty"] = True
                    st["empty_streak"] = int(st.get("empty_streak") or 0) + 1
                    out["empty_sessions"] = int(out.get("empty_sessions") or 0) + 1
                    log(f"[direct] ⚠️ phiên với miner {m['miner'][:8]}… trả escrow {max_flop} FLOP mà KHÔNG có câu trả lời "
                        f"({st['empty_streak']} lần liền)")
                    if st["empty_streak"] >= EMPTY_STREAK_MAX:
                        st.update(wait_until=now + EMPTY_HOLD_SEC, wait_why="empty answers")
                        alert(f"⚠️ FLOP direct: miner {m['miner'][:8]}… nhận escrow {st['empty_streak']} phiên liền mà không trả "
                              f"lời — ngừng mua của miner này {EMPTY_HOLD_SEC // 3600}h.")
                        st["empty_streak"] = 0
                else:
                    st.pop("empty_streak", None)
                g["pending"] = g["pending"] + [rec]
                out["opened"] += 1
                out["sessions"].append({"miner": m["miner"], "channel": ch, "escrow": max_flop, "max_tokens": tokens})
                st["sessions"] = int(st.get("sessions") or 0) + 1
                st.pop("fail_streak", None)
                st["own_ok"] = now
                breaker_ok(g)
                log(f"[direct] phiên với miner {m['miner'][:8]}… xong, kênh {ch[:12]}… "
                    f"({res.get('completion_tokens') or '?'} token, escrow {max_flop}) — chờ explorer finalized để ghi sổ")
                last = ("opened", "")
                continue
            err = last_json(se) or {}
            msg = str(err.get("message") or se.strip()[-200:] or f"exit {rc}")[:240]
            ch = str(err.get("channel") or "")
            has_ch = bool(_CHANNEL_RE.match(ch))
            low = msg.lower()
            log(f"[direct] phiên với miner {m['miner'][:8]}… thất bại (mã {rc}): {msg[:200]}"
                + (f" — kênh {ch[:12]}…" if has_ch else ""))
            unsupported = "unknown option" in low or "unknown command" in low      # lỗi cú pháp: CLI chưa làm gì
            runtime_old = "unsupported runtime spec version" in low                # SDK từ chối runtime chain mới
            below_min, min_need = min_escrow_hint(msg)                             # chain nâng escrow tối thiểu
            ambiguous = "outcome unknown" in low or "recovery failed" in low
            # Từ chối RÕ RÀNG trước khi có kênh: JSON ok:false không mơ hồ, lỗi cú pháp, hoặc Docker không khởi động được
            # container. Còn lại (thoát lỗi KHÔNG kèm JSON: container bị giết 137, Node crash...) = KHÔNG RÕ: CLI có thể đã
            # mở kênh trước khi chết. Trước đây nhánh này chỉ nghỉ 1 giờ, kênh (nếu có) không bao giờ được tìm lại.
            refused = not ambiguous and (unsupported or runtime_old or below_min or err.get("ok") is False
                                         or _never_started(cmd, rc))
            if has_ch:
                g["pending"] = g["pending"] + [{"channel": ch, "ts": now, "network": network, "miner": m["miner"],
                                                "model": m["model"], "error": msg[:120], "max_flop": max_flop,
                                                "hold": now}]   # = unknown_since nếu phiên này bị giữ 6 giờ
            elif refused:
                # CLI từ chối RÕ RÀNG trước khi có kênh (vd. ví thiếu FLOP) -> không khoá đồng nào: trả lại phần đã giữ
                # trong trần ngày, kẻo vài lần lỗi "ăn" hết trần dù chưa chi gì. Mơ hồ (quá giờ/không JSON) thì giữ.
                ds = {"day": day, "escrow": round(max(0.0, float(ds["escrow"]) - per_session), 9)}
                g["day"] = ds
                if bal["avail"] is not None:
                    bal["avail"] += Decimal(max_flop)
            if runtime_old and not has_ch:
                g.update(wait_until=now + RUNTIME_OLD_BACKOFF_SEC, wait_why="CLI too old for chain runtime")
                img = _env("FLOP_DIRECT_IMAGE") or DEFAULT_IMAGE
                if g.get("runtime_old_alerted") != img:
                    g["runtime_old_alerted"] = img
                    alert(f"⛔ FLOP direct: CLI/SDK trong image không nhận runtime hiện tại của chain ({msg[:110]}) — "
                          f"không mở được phiên nào; nghỉ chung {RUNTIME_OLD_BACKOFF_SEC // 60} phút/lần, không chặn "
                          "miner. Cần image CLI mới hơn (flop_direct.DEFAULT_IMAGE / FLOP_DIRECT_IMAGE).")
                last = ("cli_outdated", msg)
                break
            if below_min and not has_ch:
                g.update(wait_until=now + MIN_ESCROW_BACKOFF_SEC, wait_why="escrow below network minimum")
                need = f" (tối thiểu ~{min_need.normalize():f} FLOP)" if min_need else ""
                if g.get("min_escrow_alerted") != str(max_flop):
                    g["min_escrow_alerted"] = str(max_flop)
                    alert(f"⛔ FLOP direct: chain từ chối phiên escrow {max_flop} FLOP — dưới mức tối thiểu của mạng"
                          f"{need}. Không mở được phiên nào (không mất FLOP); nghỉ chung "
                          f"{MIN_ESCROW_BACKOFF_SEC // 60} phút/lần, không chặn miner. Cần nâng FLOP_DIRECT_MAX_FLOP. "
                          f"Lỗi: {msg[:110]}")
                last = ("escrow_below_min", msg)
                break
            if unsupported:
                g.update(wait_until=now + UNSUPPORTED_BACKOFF_SEC, wait_why="CLI unsupported option")
                alert(f"⛔ FLOP direct: CLI không nhận tuỳ chọn ({msg[:120]}) — dừng 24h, kiểm phiên bản image/CLI.")
                last = ("unsupported", msg)
                break
            if ambiguous or not (has_ch or refused):
                st["unknown_until"] = now + UNKNOWN_HOLD_SEC
                st["own_fail"] = now
                _note_unknown(st, now, pre_nonce, max_flop, day)
                if not has_ch:
                    _mark_orphan(g, now, network, max_flop, **orphan_kw)
                if ambiguous:
                    alert(f"⚠️ FLOP direct (miner {m['miner'][:8]}…): {msg[:160]}" + (f" — kênh {ch[:18]}…" if ch else ""))
                else:
                    alert(f"⚠️ FLOP direct: CLI thoát mã {rc} không kèm kết quả rõ ràng (miner {m['miner'][:8]}…: "
                          f"{msg[:120]}) — có thể đã mở kênh. Ngừng miner này {UNKNOWN_HOLD_SEC // 3600}h, tìm kênh của "
                          f"ví {addr[:8]}… trên explorer.")
                last = ("unknown_outcome", msg)
                breaker_fail(g, m["miner"], msg, now)
                breaker_check(g, now, alert, log)
                break                                  # "outcome unknown" thường do RPC/chain: miner kế cũng sẽ gặp
            if refused and not has_ch and any(x in low for x in _RPC_DOWN_MARKERS):
                g.update(wait_until=now + RPC_BACKOFF_SEC, wait_why="rpc unreachable")
                log(f"[direct] RPC chain không tới được — nghỉ chung {RPC_BACKOFF_SEC // 60} phút, không chặn miner "
                    f"{m['miner'][:8]}…")
                last = ("rpc_down", msg)
                break                                  # miner kế cũng dùng cùng RPC: thử lại cả lượt sau
            streak = int(st.get("fail_streak") or 0) + 1
            st["fail_streak"] = streak
            st["own_fail"] = now
            wait = min(ERROR_BACKOFF_MAX_SEC, ERROR_BACKOFF_SEC * 2 ** min(streak - 1, 8))
            st.update(wait_until=now + wait, wait_why=str(err.get("code") or "session failed")[:60])
            if streak > 1:
                log(f"[direct] miner {m['miner'][:8]}… lỗi {streak} lần liền — nghỉ {wait // 3600}h")
            last = ("no_offer" if "no live signed offer" in msg.lower() else "error", msg)
            breaker_fail(g, m["miner"], msg, now)
            if breaker_check(g, now, alert, log):
                last = ("fail_breaker", msg)
                break
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
        g["miners"] = ms
        g["miner_idx"] = (start + tried) % max(1, len(miners))
        state[KEY] = g                     # ngoại lệ giữa phiên: mốc `attempt` vẫn tới tay caller để lưu
    if out["opened"]:
        return done("opened", channel=out["sessions"][-1]["channel"],
                    reason=(None if last[0] == "opened" else f"dừng: {last[1]}"))
    if last[0] == "below_floor":
        # Mọi miner còn lại đều đòi escrow lớn hơn số ví cho phép sau khi chừa phí: phí hạ (chừa ít hơn) hoặc faucet về thì
        # escrow lớn lên — là chờ, không phải lỗi (watchdog không báo nhầm).
        return done("fee_wait" if fee_est is not None else "low_balance", reason=last[1] or None)
    if last[0] == "low_balance":
        # Ví cạn SAU khi đã chi thành công trong ~một chu kỳ faucet: đang chờ faucet cấp lại — đúng thiết kế, không
        # phải "không chi được" (watchdog không báo). Lâu hơn thế mà vẫn cạn thì faucet không về: giữ low_balance.
        if cycle_spent(g, ms, now, FAUCET_CYCLE_SEC):
            return done("faucet_wait", reason=last[1] or None)
    return done(last[0], reason=last[1] or None)
