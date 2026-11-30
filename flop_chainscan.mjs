// flop_chainscan.mjs — tìm các kênh compute mà VÍ AGENT đã mở, đọc THẲNG từ chain (không qua explorer).
//
// Dùng khi explorer (FLOPScan) sập: agent không tìm được kênh mồ côi (CLI bị ngắt nên không biết id) và escrow nằm khoá.
// Chạy BÊN TRONG image CLI chính thức (ghim digest), như flop_recover.mjs:
//   docker run -w /app --entrypoint node -e FLOP_SCAN_RPC ... <image> --input-type=module -e "<nội dung file>"
//
// Cách tìm (chỉ ĐỌC, không seed, không ký): mỗi giao dịch của ví làm nonce tăng 1. Với TỪNG khung giờ (giờ của một
// phiên bị ngắt): đổi giờ -> số block (block ~1 s, nội suy theo timestamp), rồi chia đôi khoảng block theo nonce ví ở hai
// đầu -> các block chứa giao dịch của ví; đọc sự kiện computeChannel của các block đó, giữ ChannelOpened /
// ForceOpenRequested có agent = ví. Chỉ quét các khung (không quét cả 72 giờ): RPC công khai giới hạn tần suất và không
// cho state_queryStorage, quét rộng từ runner GitHub quá 300 s (lượt 30/11 05:47Z).
// Dữ liệu sự kiện: [channelId, agent, miner, escrow, ...].
//
// Env: FLOP_SCAN_RPC (wss), FLOP_SCAN_ADDR (ví agent), FLOP_SCAN_WINDOWS (JSON [[từ_giây, tới_giây], ...], tối đa 20),
//      FLOP_SCAN_MAX_TX (tối đa block có giao dịch của ví được đọc sự kiện, mặc định 60), FLOP_SCAN_RPC_TIMEOUT_MS,
//      FLOP_SCAN_DRY=1 (chỉ kiểm SDK).
// Ra: mỗi kênh một dòng JSON {channelId, agent, miner, escrow (raw 10^18), openedAt (ms), block, event};
//     dòng cuối {"done": true, head, blocks, more}.
import { connectFlopApi } from "@flop-labs/sdk";
import { cryptoWaitReady, decodeAddress } from "@polkadot/util-crypto";

const env = process.env;
const out = (o) => console.log(JSON.stringify(o));
const hex = (u8) => Buffer.from(u8).toString("hex");
const same = (a, b) => { try { return hex(decodeAddress(a)) === hex(decodeAddress(b)); } catch { return false; } };
const OPEN_EVENTS = new Set(["ChannelOpened", "ForceOpenRequested"]);
const RPC_PAR = 2;

await cryptoWaitReady();
if (env.FLOP_SCAN_DRY === "1") {
  out({ pieces: typeof connectFlopApi === "function" ? "ok" : "missing" });
  out({ done: true });
  process.exit(0);
}
const want = env.FLOP_SCAN_ADDR || "";
let windows = [];
try { windows = JSON.parse(env.FLOP_SCAN_WINDOWS || "[]"); } catch { windows = []; }
windows = (Array.isArray(windows) ? windows : []).filter((w) => Array.isArray(w) && w[0] > 0 && w[1] >= w[0])
  .map((w) => [Number(w[0]) * 1000, Number(w[1]) * 1000]).sort((a, b) => b[0] - a[0]).slice(0, 20);
const maxTx = Math.max(1, Math.min(200, Number(env.FLOP_SCAN_MAX_TX || 60)));
try { decodeAddress(want); } catch { out({ ok: false, error: "bad address" }); process.exit(2); }
if (!windows.length) { out({ ok: false, error: "FLOP_SCAN_WINDOWS missing" }); process.exit(2); }

const api = await connectFlopApi(env.FLOP_SCAN_RPC || "wss://testnet.flop.network", undefined,
  { timeoutMs: Number(env.FLOP_SCAN_RPC_TIMEOUT_MS || 60000) });
try {
  // Đọc THÔ (state.getStorage theo hash block): không dựng api.at cho từng block dò — chậm, nhất là từ runner xa
  // (lượt 30/11 05:47Z: quét tuần tự quá 300 s). AccountInfo bắt đầu bằng nonce u32 LE; timestamp.now là u64 LE (ms).
  const accKey = api.query.system.account.key(want), tsKey = api.query.timestamp.now.key();
  const le = (h, n) => { const b = Buffer.from(String(h || "").replace(/^0x/, ""), "hex"); let v = 0; for (let i = n - 1; i >= 0; i--) v = v * 256 + (b[i] || 0); return v; };
  // RPC công khai giới hạn tần suất (-32999 "rate limit exceeded"): tối đa RPC_PAR lời gọi cùng lúc, bị giới hạn thì chờ
  // rồi thử lại (tăng dần), không dội.
  let busy = 0;
  const queue = [];
  const slot = () => (busy < RPC_PAR ? (busy++, Promise.resolve()) : new Promise((r) => queue.push(r)));
  const free = () => { const nx = queue.shift(); if (nx) nx(); else busy--; };
  const call = async (fn) => {
    for (let i = 0; ; i++) {
      await slot();
      try { return await fn(); } catch (e) {
        if (i >= 6 || !/rate limit|-32999|429/i.test(String(e?.message || e))) throw e;
      } finally { free(); }
      await new Promise((r) => setTimeout(r, 1000 * 2 ** Math.min(i, 4)));
    }
  };
  const raw = async (key, hash) => { const r = await call(() => api.rpc.state.getStorage(key, hash)); return r && r.isSome === false ? "" : r.toHex(); };
  const hashes = new Map(), nonces = new Map(), stamps = new Map();
  const hashOf = async (n) => { if (!hashes.has(n)) hashes.set(n, await call(() => api.rpc.chain.getBlockHash(n))); return hashes.get(n); };
  const nonceAt = async (n) => { if (!nonces.has(n)) nonces.set(n, le(await raw(accKey, await hashOf(n)), 4)); return nonces.get(n); };
  const tsAt = async (n) => { if (!stamps.has(n)) stamps.set(n, le(await raw(tsKey, await hashOf(n)), 8)); return stamps.get(n); };
  const headHash = await api.rpc.chain.getFinalizedHead();
  const head = (await api.rpc.chain.getHeader(headHash)).number.toNumber();
  hashes.set(head, headHash);
  const headTs = await tsAt(head);
  // Block gần giờ `t` (ms): block KHÔNG đều 1 s (có lúc ~1.25 s, có lúc chain đứng) -> nội suy có kẹp hai đầu
  // (regula falsi, xen chia đôi để chắc hội tụ) tới lệch < 3 s. Lệch vài block không sao: khung đã nới biên.
  const blockAt = async (t) => {
    if (t >= headTs) return head;
    let lo = Math.max(1, head - Math.ceil((headTs - t) / 1000 * 2) - 600), hi = head;
    let tlo = await tsAt(lo), thi = headTs;
    while (tlo > t && lo > 1) { hi = lo; thi = tlo; lo = Math.max(1, lo - 20000); tlo = await tsAt(lo); }
    if (tlo >= t) return lo;
    for (let i = 0; i < 40 && hi - lo > 1; i++) {
      let m = i % 2 === 0 ? lo + Math.round((t - tlo) / Math.max(1, thi - tlo) * (hi - lo)) : (lo + hi) >> 1;
      m = Math.min(hi - 1, Math.max(lo + 1, m));
      const tm = await tsAt(m);
      if (Math.abs(tm - t) < 3000) return m;
      if (tm < t) { lo = m; tlo = tm; } else { hi = m; thi = tm; }
    }
    return lo;
  };
  // Chia đôi theo nonce: đoạn có nonce hai đầu khác nhau thì chia tiếp; đoạn 1 block -> block đó chứa giao dịch của ví.
  const hits = new Set();
  const seg = async (a, na, b, nb) => {
    if (na === nb) return;
    if (b - a === 1) { hits.add(b); return; }
    const m = (a + b) >> 1, nm = await nonceAt(m);
    await seg(a, na, m, nm);
    await seg(m, nm, b, nb);
  };
  // Các khung chạy song song; số lời gọi RPC cùng lúc vẫn bị hàng đợi `call` giới hạn ở RPC_PAR.
  await Promise.all(windows.map(async ([from, to]) => {
    const a = Math.max(1, (await blockAt(from)) - 60), b = Math.min(head, (await blockAt(to)) + 60);
    if (b > a) await seg(a, await nonceAt(a), b, await nonceAt(b));
  }));
  const list = [...hits];
  const more = list.length > maxTx;
  const blocks = list.sort((x, y) => y - x).slice(0, maxTx).sort((x, y) => x - y);
  for (let i = 0; i < blocks.length; i += RPC_PAR) {
    const part = await Promise.all(blocks.slice(i, i + RPC_PAR).map(async (b) => {
      const h = await hashOf(b);
      const evs = await call(async () => (await api.at(h)).query.system.events());
      return { b, ts: await tsAt(b), evs };
    }));
    for (const { b, ts, evs } of part) {
      for (const { event } of evs) {
        if (event.section !== "computeChannel" || !OPEN_EVENTS.has(event.method)) continue;
        const d = event.data.toJSON();
        if (!Array.isArray(d) || d.length < 4 || !same(String(d[1] || ""), want)) continue;
        let escrow = "";
        try { escrow = BigInt(String(d[3])).toString(); } catch { escrow = ""; }
        out({ channelId: String(d[0]).toLowerCase(), agent: String(d[1]), miner: String(d[2] || ""), escrow,
              openedAt: ts, block: b, event: event.method });
      }
    }
  }
  out({ done: true, head, blocks: blocks.length, more });
} catch (e) {
  out({ ok: false, error: String(e?.message || e).slice(0, 300) });
} finally {
  await api.disconnect().catch(() => {});
}
process.exit(0);
