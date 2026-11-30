// flop_chainscan.mjs — tìm các kênh compute mà VÍ AGENT đã mở, đọc THẲNG từ chain (không qua explorer).
//
// Dùng khi explorer (FLOPScan) sập: agent không tìm được kênh mồ côi (CLI bị ngắt nên không biết id) và escrow nằm khoá.
// Chạy BÊN TRONG image CLI chính thức (ghim digest), như flop_recover.mjs:
//   docker run -w /app --entrypoint node -e FLOP_SCAN_RPC ... <image> --input-type=module -e "<nội dung file>"
//
// Cách tìm (chỉ ĐỌC, không seed, không ký): mỗi giao dịch của ví làm nonce tăng 1. Tìm nhị phân block đầu tiên mà nonce
// vượt qua k (k = nonce ở mốc FLOP_SCAN_SINCE_MS ... nonce ở block đã chốt) -> đó là block chứa giao dịch thứ k của ví;
// đọc sự kiện computeChannel của block đó, giữ ChannelOpened / ForceOpenRequested có agent = ví.
// Dữ liệu sự kiện: [channelId, agent, miner, escrow, ...].
//
// Env: FLOP_SCAN_RPC (wss), FLOP_SCAN_ADDR (ví agent), FLOP_SCAN_SINCE_MS (ms; chỉ kênh mở từ lúc này),
//      FLOP_SCAN_MAX_TX (tối đa giao dịch soát, mặc định 60), FLOP_SCAN_RPC_TIMEOUT_MS, FLOP_SCAN_DRY=1 (chỉ kiểm SDK).
// Ra: mỗi kênh một dòng JSON {channelId, agent, miner, escrow (raw 10^18), openedAt (ms), block, event};
//     dòng cuối {"done": true, head, scanned, more}.
import { connectFlopApi } from "@flop-labs/sdk";
import { cryptoWaitReady, decodeAddress } from "@polkadot/util-crypto";

const env = process.env;
const out = (o) => console.log(JSON.stringify(o));
const hex = (u8) => Buffer.from(u8).toString("hex");
const same = (a, b) => { try { return hex(decodeAddress(a)) === hex(decodeAddress(b)); } catch { return false; } };
const OPEN_EVENTS = new Set(["ChannelOpened", "ForceOpenRequested"]);

await cryptoWaitReady();
if (env.FLOP_SCAN_DRY === "1") {
  out({ pieces: typeof connectFlopApi === "function" ? "ok" : "missing" });
  out({ done: true });
  process.exit(0);
}
const want = env.FLOP_SCAN_ADDR || "";
const since = Number(env.FLOP_SCAN_SINCE_MS || 0);
const maxTx = Math.max(1, Math.min(200, Number(env.FLOP_SCAN_MAX_TX || 60)));
try { decodeAddress(want); } catch { out({ ok: false, error: "bad address" }); process.exit(2); }
if (!(since > 0)) { out({ ok: false, error: "FLOP_SCAN_SINCE_MS missing" }); process.exit(2); }

const api = await connectFlopApi(env.FLOP_SCAN_RPC || "wss://testnet.flop.network", undefined,
  { timeoutMs: Number(env.FLOP_SCAN_RPC_TIMEOUT_MS || 60000) });
try {
  const headHash = await api.rpc.chain.getFinalizedHead();
  const head = (await api.rpc.chain.getHeader(headHash)).number.toNumber();
  const cache = new Map();
  const atBlock = async (n) => {
    if (!cache.has(n)) {
      const at = await api.at(await api.rpc.chain.getBlockHash(n));
      cache.set(n, { at, ts: (await at.query.timestamp.now()).toNumber(), nonce: (await at.query.system.account(want)).nonce.toNumber() });
    }
    return cache.get(n);
  };
  // Block đầu tiên có timestamp >= since (block ~1 s; lùi đủ xa rồi tìm nhị phân).
  const headTs = (await atBlock(head)).ts;
  let lo = Math.max(1, head - Math.ceil(Math.max(0, headTs - since) / 1000 * 2) - 600), hi = head;
  if ((await atBlock(lo)).ts >= since) lo = Math.max(1, lo - 1);
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if ((await atBlock(m)).ts < since) lo = m; else hi = m; }
  const start = lo;                                   // ts(start) < since: nonce ở đây = số giao dịch TRƯỚC mốc
  const n0 = (await atBlock(start)).nonce, n1 = (await atBlock(head)).nonce;
  const first = Math.max(n0, n1 - maxTx);            // quá nhiều giao dịch: soát các giao dịch MỚI nhất
  const seen = new Set();
  let from = start;
  for (let k = first; k < n1; k++) {
    let a = from, b = head;                           // nonce(a) <= k < nonce(b)
    if ((await atBlock(a)).nonce > k) a = start;
    while (b - a > 1) { const m = (a + b) >> 1; if ((await atBlock(m)).nonce > k) b = m; else a = m; }
    from = b;
    if (seen.has(b)) continue;
    seen.add(b);
    const { at, ts } = await atBlock(b);
    for (const { event } of await at.query.system.events()) {
      if (event.section !== "computeChannel" || !OPEN_EVENTS.has(event.method)) continue;
      const d = event.data.toJSON();
      if (!Array.isArray(d) || d.length < 4 || !same(String(d[1] || ""), want)) continue;
      let escrow = "";
      try { escrow = BigInt(String(d[3])).toString(); } catch { escrow = ""; }
      out({ channelId: String(d[0]).toLowerCase(), agent: String(d[1]), miner: String(d[2] || ""), escrow,
            openedAt: ts, block: b, event: event.method });
    }
  }
  out({ done: true, head, scanned: n1 - first, more: first > n0 });
} catch (e) {
  out({ ok: false, error: String(e?.message || e).slice(0, 300) });
} finally {
  await api.disconnect().catch(() => {});
}
process.exit(0);
