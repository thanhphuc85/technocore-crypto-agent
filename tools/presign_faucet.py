"""Ký SẴN các yêu cầu xin faucet testnet (làn agent) cho nhiều ngày — để máy nhà tự gửi đúng giờ mà KHÔNG giữ seed.

Faucet chỉ cần chữ ký trên `flop-faucet-agent/v1|<genesis>|<địa chỉ>|<nonce>`. Chữ ký gắn cứng địa chỉ ví agent: ai cầm
được cũng chỉ làm faucet chuyển FLOP VÀO ví đó, nên file chữ ký không phải bí mật (dù vậy đừng đăng công khai).

- Seed nhập ẨN (getpass), chỉ nằm trong RAM; file ra KHÔNG chứa seed.
- Địa chỉ suy ra phải đúng `--expect`; mạng và genesis đọc từ faucet `/chain` phải khớp testnet trước khi ký.
- Mỗi ngày (UTC) ký 24 KHUNG GIỜ (mặc định hh:05 mỗi giờ): máy có thể ngủ lúc tới hạn và chỉ gửi khi bạn mở máy, nên
  mốc 24 giờ trôi dần trong ngày — giờ nào cũng phải có sẵn chữ ký. nonce = mili giây UTC của khung đó (thập phân,
  tăng dần), nên dù faucet có đòi nonce gần giờ gửi thì chữ ký dùng (khung vừa qua, ≤ 1 giờ) vẫn khớp.

Cách chạy (từ thư mục repo, mỗi tháng một lần):
  python tools/presign_faucet.py --expect <địa chỉ ví agent>
30/12 (chủ ví): ký DÀY, 5 phút một chữ ký (phút 04, 09, 14, ... 59 mỗi giờ, gồm cả các khung :04/:24/:44 cũ), để máy nhà thay
đơn bị faucet giữ mà không trả sau ~5 phút thay vì đợi khung 20 phút kế tiếp:
  python tools/presign_faucet.py --expect <địa chỉ ví agent> --every 5 --days 90
Ra: %USERPROFILE%\\.flop-faucet\\faucet_presigned.json (đổi bằng --out). Gửi tự động: tools/send_presigned_claim.py.
"""
import argparse
import calendar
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

import flop_agent_claim as fac  # noqa: E402
import flop_gateway  # noqa: E402
from claim_faucet import http_get, read_seed  # noqa: E402

DEFAULT_SLOTS = ",".join(f"{h:02d}:05" for h in range(24))
DEFAULT_DIR = Path(os.environ.get("USERPROFILE") or Path.home()) / ".flop-faucet"


def every_slots(minutes: int, offset: int = 4) -> str:
    """Khung HH:MM cách nhau `minutes` phút, bắt đầu từ phút `offset` của mỗi giờ (5 -> 00:04, 00:09, ..., 23:59)."""
    if not 1 <= minutes <= 60 or 60 % minutes:
        raise ValueError("--every phải chia hết 60 (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)")
    return ",".join(f"{h:02d}:{m:02d}" for h in range(24) for m in range(offset % minutes, 60, minutes))


def slot_times(start_day: str, days: int, slots: str) -> list:
    """Mốc giây UTC của từng khung: `days` ngày từ `start_day` (YYYY-MM-DD), mỗi ngày các giờ trong `slots` (HH:MM)."""
    base = calendar.timegm(time.strptime(start_day, "%Y-%m-%d"))
    hm = []
    for s in slots.split(","):
        h, m = s.strip().split(":")
        if not (0 <= int(h) < 24 and 0 <= int(m) < 60):
            raise ValueError(f"khung giờ sai: {s!r}")
        hm.append(int(h) * 3600 + int(m) * 60)
    return sorted(base + d * 86400 + x for d in range(days) for x in hm)


def build(key, address: str, genesis: str, times: list) -> dict:
    claims = []
    for t in times:
        nonce = str(int(t) * 1000)
        claims.append({"nonce": nonce, "not_before": int(t),
                       "signature": fac.sign(key, fac.message(genesis, address, nonce), False)})
    return {"version": 1, "address": address, "genesis": genesis, "variant": "raw",
            "created": int(time.time()), "claims": claims}


def main(argv=None, *, prompt=None, get=http_get, now=None):
    ap = argparse.ArgumentParser(description="Ký sẵn yêu cầu xin faucet testnet cho nhiều ngày (không lưu seed).")
    ap.add_argument("--expect", required=True, help="địa chỉ SS58 của ví agent; seed phải suy ra đúng địa chỉ này")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--slots", default=DEFAULT_SLOTS, help="giờ UTC mỗi ngày, HH:MM ngăn dấu phẩy")
    ap.add_argument("--every", type=int, default=None, help="ký mỗi N phút (thay --slots), ví dụ 5")
    ap.add_argument("--start", default=None, help="ngày UTC bắt đầu YYYY-MM-DD (mặc định hôm nay)")
    ap.add_argument("--out", default=str(DEFAULT_DIR / "faucet_presigned.json"))
    args = ap.parse_args(argv)
    if not 1 <= args.days <= 92:
        print("--days phải trong 1..92")
        return 1
    if args.every is not None:
        try:
            args.slots = every_slots(args.every)
        except ValueError as e:
            print(e)
            return 1
    status, chain = get(f"{fac.base_url()}/chain")
    gen = str((chain or {}).get("genesisHash") or "").lower() if isinstance(chain, dict) else ""
    if status != 200 or (chain or {}).get("network") != "testnet" or gen != fac.expected_genesis():
        print(f"Faucet /chain không khớp testnet ({status}, {str(gen)[:12]}…) — dừng, không ký.")
        return 1
    key = read_seed(prompt) if prompt else read_seed()
    if key is None:
        return 1
    addr = flop_gateway.wallet_address(key)
    if addr != args.expect.strip():
        print(f"Địa chỉ suy ra {addr[:8]}…{addr[-4:]} KHÁC ví mong đợi. Sai seed — dừng, không ký.")
        return 1
    t0 = now if now is not None else time.time()
    start = args.start or time.strftime("%Y-%m-%d", time.gmtime(t0))
    times = [t for t in slot_times(start, args.days, args.slots) if t >= t0 - 86400]
    doc = build(key, addr, gen, times)
    key = None
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    os.replace(tmp, out)
    first, last = doc["claims"][0]["not_before"], doc["claims"][-1]["not_before"]
    print(f"Đã ký sẵn {len(doc['claims'])} yêu cầu cho ví {addr[:8]}…{addr[-4:]}, từ "
          f"{time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(first))} tới {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(last))}.")
    print(f"File: {out}  (không chứa seed). Gửi tự động: tools/send_presigned_claim.py")
    return 0


if __name__ == "__main__":
    code = main()
    try:
        input("Xong. Nhấn Enter để đóng (seed bị xoá khỏi bộ nhớ khi chương trình thoát)…")
    except EOFError:
        pass
    sys.exit(code)
