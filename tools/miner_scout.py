"""Dò miner testnet mới cho đường direct — CHỈ ĐỌC và BÁO, không tự thêm vào FLOP_DIRECT_MINERS.

Chạy mỗi 4 giờ trên GitHub Actions (.github/workflows/miner_scout.yml). Không seed, không mở kênh, không tốn FLOP.

1. Tìm endpoint do operator tự đăng trong issue/bình luận gần đây của flop-labs/network (không có nguồn chính thức:
   /api/session-offers trống). Mỗi endpoint giữ kèm các địa chỉ SS58 nhắc CÙNG đoạn văn.
2. Hỏi từng endpoint bằng tools/miner_probe.mjs (chạy trong image CLI ghim digest, dùng SDK của FLOP): chữ ký khoá
   phiên hợp lệ, đúng genesis testnet, tài khoản endpoint khai trùng một địa chỉ nhắc cùng đoạn, đúng Qwen3-8B, ready.
3. Đọc kênh của tài khoản đó trên explorer: trong WINDOW_SEC (mặc định 3 giờ) trả đều cho NHIỀU agent khác (không
   tính ví mình), tỉ lệ
   PAID cao, kết cục gần nhất PAID, miner nhận ~85%, mọi kênh PAID đúng model.
4. Miner ĐANG CÓ trong danh sách: báo cái nào trong cửa sổ đó không trả cho ai / đang hỏng.
5. Có gì mới thì nhắn Telegram (cùng nội dung chỉ nhắc lại sau REPEAT_SEC); luôn ghi tóm tắt vào job summary.

Nội dung issue là dữ liệu KHÔNG tin cậy: chỉ lấy địa chỉ SS58 hợp lệ (checksum) và URL https dạng host[:cổng];
không bao giờ chép văn bản tự do của issue vào tin nhắn. Việc thêm miner vẫn do người duyệt.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402

import flop_direct as fd  # noqa: E402

REPO = "flop-labs/network"
EXPLORER = "https://testnet.flopscan.io"
GENESIS = "0x918abd58fb16306b30ef3886514cfaebffecb4de43e82b6f8ec4795c43cfd800"
QWEN3_8B = "2dc476dabd39fb86d216e04f3c50313a22fa9e5bfa65f8e236557c30ddfaba55"
MODEL_SLUG = "qwen/qwen3-8b"
UA = "technocore-miner-scout/1"
PROBE_SCRIPT = Path(__file__).resolve().parent / "miner_probe.mjs"
PROBE_PARALLEL = 8                # = số lời hỏi cùng lúc trong miner_probe.mjs
LOOKBACK_DAYS = 4
MAX_ISSUES = 60
MAX_PROBES = 120                  # 30/11: 108 endpoint trong issue, 40 thì bỏ sót phần lớn (thăm dò song song)
DAY = 86400
# Cửa sổ chấm điểm: 24 giờ trộn cả giai đoạn trước một lần đổi runtime (30/11 nâng 1014042: không ứng viên nào đạt dù
# nhiều miner đang trả đều) -> mặc định 3 giờ gần nhất (FLOP_SCOUT_WINDOW_H, 1..24).
try:
    WINDOW_SEC = int(max(1.0, min(24.0, float(os.environ.get("FLOP_SCOUT_WINDOW_H") or 3))) * 3600)
except ValueError:
    WINDOW_SEC = 3 * 3600
WINDOW_LABEL = f"{WINDOW_SEC // 3600}h"
MIN_PAID_24H = 5                  # số phiên PAID tối thiểu TRONG CỬA SỔ (tên giữ cho tương thích)
MIN_AGENTS_24H = 3
MIN_PAID_RATIO = 0.6              # 30/11: tỉ lệ thành công trung vị toàn mạng ~33%; miner tốt nhất ~65-90%
MINER_SHARE = 0.85
# Escrow CỠ CỦA VÍ (như fd.miner_paid_rate của #338): miner đặt escrow tối thiểu (138-201-203-184 m2/m7 chỉ trả khi
# >= 3.5) trả đều kênh lớn của agent khác nhưng hỏng mọi kênh cỡ của ví -> phải có >= MIN_BAND_PAID phiên PAID ở cỡ đó,
# và (khi đủ BAND_MIN_DECIDED kết cục) tỉ lệ PAID ở cỡ đó >= MIN_PAID_RATIO.
MIN_BAND_PAID = 2
BAND_MIN_DECIDED = 4
REPEAT_SEC = 3 * DAY
STATE_FILE = Path(os.environ.get("FLOP_SCOUT_STATE") or "scout_state.json")

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_SS58_RE = re.compile(r"(?<![1-9A-Za-z])5[1-9A-HJ-NP-Za-km-z]{47}(?![1-9A-Za-z])")
_URL_RE = re.compile(r"https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)"
                     r"(?::([0-9]{2,5}))?(?![a-z0-9.-])", re.I)
_SKIP_HOSTS = ("github.com", "githubusercontent.com", "flop.network", "flopscan.io", "flop.finance", "huggingface.co",
               "npmjs.org", "npmjs.com", "x.com", "twitter.com", "docker.io", "docker.com", "ghcr.io", "t.me",
               "discord.gg", "discord.com", "google.com", "youtube.com", "medium.com", "nvidia.com", "pypi.org",
               "cloudflare.com", "letsencrypt.org", "example.com", "example.org", "localhost")


def ss58_pubkey(addr: str):
    """32 byte khoá công khai (hex) của địa chỉ SS58 prefix 42 có checksum đúng, hoặc None."""
    n = 0
    try:
        for ch in addr:
            n = n * 58 + _B58.index(ch)
        raw = n.to_bytes(35, "big")
    except (ValueError, OverflowError):
        return None
    if raw[0] != 42:
        return None
    chk = hashlib.blake2b(b"SS58PRE" + raw[:33], digest_size=64).digest()[:2]
    return raw[1:33].hex() if chk == raw[33:] else None


def endpoint_of(host: str, port) -> str:
    return f"https://{host.lower()}" + (f":{int(port)}" if port and int(port) != 443 else "")


def extract(texts) -> dict:
    """[(số issue, văn bản)] -> {endpoint: {"accounts": {pubkey hex: ss58}, "issues": [số]}}. Chỉ lấy đoạn có CẢ
    địa chỉ SS58 hợp lệ lẫn URL https; endpoint chỉ là host[:cổng] (bỏ đường dẫn)."""
    found = {}
    for num, text in texts:
        if not isinstance(text, str):
            continue
        addrs = {}
        for a in _SS58_RE.findall(text):
            pk = ss58_pubkey(a)
            if pk:
                addrs[pk] = a
        if not addrs:
            continue
        for host, port in _URL_RE.findall(text):
            h = host.lower()
            if any(h == s or h.endswith("." + s) for s in _SKIP_HOSTS):
                continue
            if re.fullmatch(r"[0-9.]+", h) or h.endswith((".local", ".internal", ".lan", ".home.arpa")):
                continue                                   # IP trần / tên mạng nội bộ: không gọi tới từ runner
            if port and not 1 <= int(port) <= 65535:
                continue
            ep = endpoint_of(h, port)
            e = found.setdefault(ep, {"accounts": {}, "issues": []})
            e["accounts"].update(addrs)
            if num not in e["issues"]:
                e["issues"].append(num)
    return found


def github_texts(token: str, now: float, get=requests.get) -> list:
    """Văn bản (thân + bình luận gần đây) của các issue flop-labs/network cập nhật trong LOOKBACK_DAYS ngày."""
    hdr = {"Accept": "application/vnd.github+json", "User-Agent": UA}
    if token:
        hdr["Authorization"] = f"Bearer {token}"
    since_day = time.strftime("%Y-%m-%d", time.gmtime(now - LOOKBACK_DAYS * DAY))
    since_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - LOOKBACK_DAYS * DAY))
    out, seen = [], set()
    for q in (f"repo:{REPO} is:issue endpoint updated:>={since_day}", f"repo:{REPO} is:issue miner https updated:>={since_day}"):
        r = get("https://api.github.com/search/issues", params={"q": q, "sort": "updated", "per_page": "50"},
                headers=hdr, timeout=30)
        r.raise_for_status()
        for it in (r.json().get("items") or [])[:MAX_ISSUES]:
            num = it.get("number")
            if not isinstance(num, int) or num in seen or len(seen) >= MAX_ISSUES:
                continue
            seen.add(num)
            out.append((num, it.get("body") or ""))
            if int(it.get("comments") or 0) > 0:
                c = get(f"https://api.github.com/repos/{REPO}/issues/{num}/comments",
                        params={"since": since_iso, "per_page": "100"}, headers=hdr, timeout=30)
                if c.status_code == 200:
                    out += [(num, x.get("body") or "") for x in c.json() if isinstance(x, dict)]
    return out


def probe(endpoints, runner=subprocess.run) -> dict:
    """{endpoint: kết quả miner_probe.mjs}. Chạy trong image CLI ghim digest (như flop_recover.mjs)."""
    eps = list(endpoints)[:MAX_PROBES]
    if not eps:
        return {}
    env = dict(os.environ, FLOP_SCOUT_ENDPOINTS=json.dumps(eps), FLOP_SCOUT_GENESIS=GENESIS,
               FLOP_SCOUT_MAX=str(MAX_PROBES))
    cmd = fd.recover_command(["FLOP_SCOUT_ENDPOINTS", "FLOP_SCOUT_GENESIS", "FLOP_SCOUT_MAX"])
    if cmd is None:
        raise RuntimeError("cần image Docker của CLI (FLOP_DIRECT_CLI đang đặt)")
    res = runner(cmd + ["--input-type=module", "-e", PROBE_SCRIPT.read_text(encoding="utf-8")], env=env,
                 capture_output=True, text=True, timeout=60 + 35 * -(-len(eps) // PROBE_PARALLEL))
    out = {}
    for line in (res.stdout or "").splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict) and isinstance(o.get("endpoint"), str):
            out[o["endpoint"]] = o
    if not out and res.returncode != 0:
        raise RuntimeError(f"miner_probe.mjs lỗi (mã {res.returncode}): {(res.stderr or '')[-200:]}")
    return out


_EXPLORER_DOWN = {"down": False}


def explorer_channels(miner: str, get=requests.get, sleep=time.sleep):
    """Kênh gần đây của miner, hoặc None khi explorer không trả lời. Hỏng một lần (sau 3 lần thử) thì cả lượt coi
    explorer sập: các miner sau trả None ngay, không chờ thêm (FLOPScan hay 503 "Era-T reader unavailable")."""
    if _EXPLORER_DOWN["down"]:
        return None
    for i in range(3):
        try:
            r = get(f"{EXPLORER}/api/compute-channels", params={"miner": miner, "limit": "100"},
                    headers={"User-Agent": UA}, timeout=20)
            if r.status_code == 200:
                d = r.json()
                if isinstance(d, dict) and isinstance(d.get("data"), list):
                    return d["data"]
        except (requests.RequestException, ValueError):
            pass
        if i < 2:
            sleep(3 * (i + 1))
    _EXPLORER_DOWN["down"] = True
    return None


def escrow_cap():
    """Escrow mỗi phiên của ví (FLOP_DIRECT_MAX_FLOP, không thì trần escrow mặc định), hoặc None."""
    try:
        cfg, _ = fd.config()
        v = cfg.get("max_flop") or cfg.get("escrow_cap")
        return float(v) if v and float(v) > 0 else None
    except Exception:
        return None


def band(rows, now: float, max_escrow) -> tuple:
    """(PAID, đã có kết cục) trong WINDOW_SEC, chỉ kênh escrow trong [x0.25, x1.05] max_escrow."""
    now = int(now)
    lo, hi = float(max_escrow) / 4 * 1e18, float(max_escrow) * 1.05 * 1e18
    paid = dec = 0
    for r in rows or []:
        try:
            t = int(r.get("openedAt")) // 1000
            e = int(r.get("escrow"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not 0 <= now - t <= WINDOW_SEC or not lo <= e <= hi:
            continue
        pay = str(r.get("paymentStatus") or "").upper()
        if pay == "PAID":
            paid += 1
            dec += 1
        elif pay == "REFUNDED" or now - t > fd.HEALTH_LOCKED_SEC:
            dec += 1
    return paid, dec


def stats(rows, now: float, self_pub: str = "", max_escrow=None) -> dict:
    """Số liệu trong WINDOW_SEC của một miner từ kênh explorer (mọi agent). `max_escrow`: thêm "band" = số liệu ở
    escrow cỡ của ví."""
    now = int(now)
    day = []
    for r in rows or []:
        try:
            if now - int(r.get("openedAt")) // 1000 <= WINDOW_SEC:
                day.append(r)
        except (TypeError, ValueError, AttributeError):
            continue
    paid = [r for r in day if str(r.get("paymentStatus") or "").upper() == "PAID"]
    decided = [r for r in day if str(r.get("paymentStatus") or "").upper() in ("PAID", "REFUNDED")
               or now - int(r.get("openedAt")) // 1000 > fd.HEALTH_LOCKED_SEC]
    agents = {ss58_pubkey(str(r.get("agent") or "")) for r in paid} - {None, self_pub}
    shares = []
    for r in paid:
        try:
            shares.append(int(r.get("minerPaid")) / int(r.get("escrow")))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    hashes = {str(r.get("modelHash") or "").lower().removeprefix("0x") for r in paid}
    label = fd.miner_health(rows, now)[0]
    return {"channels": len(day), "paid": len(paid), "ratio": (len(paid) / len(decided)) if decided else 0.0,
            "agents": len(agents), "share": (sum(shares) / len(shares)) if shares else None,
            "hashes": sorted(h for h in hashes if h), "latest_paid": fd.latest_outcome_paid(rows, now), "label": label,
            "band": list(band(rows, now, max_escrow)) if max_escrow else None, "cap": max_escrow}


def qualifies(pr: dict, st: dict) -> list:
    """Lý do KHÔNG đạt (rỗng = đạt)."""
    why = []
    if not pr.get("ok"):
        why.append("chữ ký info-proof không hợp lệ / không trả lời")
    if not pr.get("genesis"):
        why.append("không phải testnet")
    if pr.get("model_hash") != QWEN3_8B:
        why.append(f"model {pr.get('slug') or '?'} (không phải Qwen3-8B)")
    if not pr.get("ready"):
        why.append("chưa ready")
    if st is None:
        why.append("explorer không đọc được")
        return why
    if st["paid"] < MIN_PAID_24H:
        why.append(f"chỉ {st['paid']} phiên PAID/{WINDOW_LABEL}")
    if st["agents"] < MIN_AGENTS_24H:
        why.append(f"chỉ {st['agents']} agent khác trả")
    if st["ratio"] < MIN_PAID_RATIO:
        why.append(f"tỉ lệ PAID {st['ratio']:.0%}")
    if st["latest_paid"] is not True:
        why.append("kênh gần nhất không PAID")
    if st["share"] is None or abs(st["share"] - MINER_SHARE) > 0.01:
        why.append("miner không nhận ~85%")
    if st["hashes"] and st["hashes"] != [QWEN3_8B]:
        why.append("có kênh PAID khác model")
    b = st.get("band")
    if b:
        size = f"escrow cỡ ví (<= {st['cap']:g} FLOP)"
        if b[0] < MIN_BAND_PAID:
            why.append(f"chỉ {b[0]} phiên PAID ở {size}/{WINDOW_LABEL}")
        elif b[1] >= BAND_MIN_DECIDED and b[0] / b[1] < MIN_PAID_RATIO:
            why.append(f"tỉ lệ PAID ở {size} {b[0] / b[1]:.0%}")
    return why


def configured() -> list:
    errs = []
    return [m for m in fd.miners_config(errs) if isinstance(m, dict)]


def scout(now: float, *, texts, probe_fn, channels_fn, current, self_pub: str = "", max_escrow=None) -> dict:
    found = extract(texts)
    cur_pub = {ss58_pubkey(m["miner"]) for m in current}
    cur_eps = {m["endpoint"].rstrip("/").lower() for m in current}
    fresh = {ep: v for ep, v in found.items() if ep not in cur_eps and not (set(v["accounts"]) <= cur_pub)}
    proofs = probe_fn(sorted(fresh)) if fresh else {}
    cands, rejected, down = [], [], False
    for ep in sorted(fresh):
        pr = proofs.get(ep) or {"ok": False, "error": "không có kết quả"}
        acct = str(pr.get("account") or "")
        ss58 = fresh[ep]["accounts"].get(acct)
        issues = fresh[ep]["issues"]
        if not ss58:
            rejected.append({"endpoint": ep, "why": ["tài khoản endpoint khai không trùng địa chỉ nào nhắc cùng đoạn"
                                                     if pr.get("ok") else (pr.get("error") or "không trả lời")],
                             "issues": issues})
            continue
        if ss58_pubkey(ss58) in cur_pub:
            continue                                          # miner đã có, chỉ khác endpoint
        rows = channels_fn(ss58) if channels_fn else None
        down = down or rows is None
        st = stats(rows, now, self_pub, max_escrow) if rows is not None else None
        why = qualifies(pr, st)
        row = {"miner": ss58, "endpoint": ep, "issues": issues, "stats": st, "why": why}
        (cands if not why else rejected).append(row)
    dead = []
    for m in current:
        rows = channels_fn(m["miner"])
        if rows is None:
            down = True
            continue
        st = stats(rows, now, self_pub, max_escrow)
        if st["paid"] == 0 or st["label"] == "stale":
            dead.append({"miner": m["miner"], "endpoint": m["endpoint"], "stats": st})
    return {"candidates": cands, "rejected": rejected, "dead": dead, "found": len(found), "probed": len(fresh),
            "explorer_down": down}


def _fmt_stats(st) -> str:
    if not st:
        return "không đọc được explorer"
    share = f", miner nhận {st['share']:.0%}" if st.get("share") is not None else ""
    b = st.get("band")
    size = f", cỡ ví {b[0]}/{b[1]} PAID" if b else ""
    return f"{WINDOW_LABEL}: {st['paid']}/{st['channels']} phiên PAID, {st['agents']} agent khác trả{share}{size}"


def message(rep: dict) -> str:
    lines = []
    if rep["candidates"]:
        lines.append(f"🔎 Miner mới đạt kiểm tra ({len(rep['candidates'])}):")
        for c in rep["candidates"]:
            lines += [f"• {c['miner'][:8]}… {c['endpoint']}", f"  {_fmt_stats(c['stats'])}",
                      f"  nguồn: flop-labs/network #{', #'.join(str(i) for i in c['issues'][:3])}",
                      f"  dòng thêm: {c['miner']} {c['endpoint']} {MODEL_SLUG}"]
        lines.append("Muốn thêm: nhắn Claude \"thêm <8 ký tự đầu>\". Endpoint là do operator tự đăng (không chính thức).")
    if rep["dead"]:
        lines.append(f"⚠️ Miner trong danh sách không trả {WINDOW_LABEL} / đang hỏng ({len(rep['dead'])}):")
        for d in rep["dead"]:
            lines.append(f"• {d['miner'][:8]}… {d['endpoint']} — {_fmt_stats(d['stats'])}")
    return "\n".join(lines)


def report_key(rep: dict) -> str:
    k = sorted("c:" + c["miner"] for c in rep["candidates"]) + sorted("d:" + d["miner"] for d in rep["dead"])
    return hashlib.sha256("|".join(k).encode()).hexdigest()[:16]


def should_send(rep: dict, state: dict, now: float) -> bool:
    if not rep["candidates"] and not rep["dead"]:
        return False
    return state.get("key") != report_key(rep) or now - float(state.get("at") or 0) >= REPEAT_SEC


def telegram(text: str, post=requests.post) -> bool:
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not tok or not chat:
        print("[scout] thiếu TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID — chỉ ghi job summary")
        return False
    try:
        r = post(f"https://api.telegram.org/bot{tok}/sendMessage", data={"chat_id": chat, "text": text[:3900]},
                 timeout=15)
        print(f"[scout] Telegram HTTP {r.status_code}")      # không in body (có thể vọng token)
        return r.status_code == 200
    except requests.RequestException as e:
        print(f"[scout] gửi Telegram lỗi ({type(e).__name__})")
        return False


def summary(rep: dict) -> str:
    out = [f"### Miner scout — {time.strftime('%Y-%m-%d %H:%MZ', time.gmtime())}",
           f"Endpoint tìm thấy: {rep['found']}, mới cần kiểm: {rep['probed']}, đạt: {len(rep['candidates'])}, "
           f"miner hiện có không trả: {len(rep['dead'])}", ""]
    if rep.get("explorer_down"):
        out += ["⚠️ Explorer (FLOPScan) không trả lời — chưa chấm được số liệu kênh; lượt sau chấm lại.", ""]
    for c in rep["candidates"]:
        out.append(f"- ✅ `{c['miner']}` {c['endpoint']} — {_fmt_stats(c['stats'])}")
    for r in rep["rejected"]:
        who = f"`{r['miner'][:8]}…` " if r.get("miner") else ""
        out.append(f"- ❌ {who}{r['endpoint']} — {'; '.join(r['why'])[:200]}")
    for d in rep["dead"]:
        out.append(f"- ⚠️ `{d['miner'][:8]}…` {d['endpoint']} — {_fmt_stats(d['stats'])}")
    return "\n".join(out)


def main() -> int:
    now = time.time()
    current = configured()
    self_pub = ss58_pubkey(os.environ.get("FLOP_SCOUT_SELF", "").strip()) or ""
    texts = github_texts(os.environ.get("GITHUB_TOKEN", ""), now)
    rep = scout(now, texts=texts, probe_fn=probe, channels_fn=explorer_channels, current=current, self_pub=self_pub,
                max_escrow=escrow_cap())
    s = summary(rep)
    print(s)
    sf = os.environ.get("GITHUB_STEP_SUMMARY")
    if sf:
        with open(sf, "a", encoding="utf-8") as fh:
            fh.write(s + "\n")
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    if should_send(rep, state, now) and telegram(message(rep)):
        state = {"key": report_key(rep), "at": int(now)}
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
