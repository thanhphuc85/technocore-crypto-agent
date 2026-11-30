// miner_probe.mjs — hỏi endpoint miner "bạn là ai" và kiểm câu trả lời bằng chính SDK của FLOP.
//
// Chạy BÊN TRONG image CLI chính thức (ghim digest), như flop_recover.mjs:
//   docker run -w /app --entrypoint node -e FLOP_SCOUT_ENDPOINTS ... <image> --input-type=module -e "<nội dung file>"
//
// Với mỗi endpoint: POST <endpoint>/session/info-proof với một thử thách ngẫu nhiên 32 byte (fetchSessionInfoProof
// của SDK: không theo redirect, tối đa 16 KiB, 25 s), rồi verifySessionInfoProof của SDK kiểm chữ ký sr25519 của
// khoá phiên trên đúng thử thách + genesis testnet + tài khoản + model mà endpoint tự khai.
// KHÔNG mở kênh, KHÔNG ký giao dịch, KHÔNG cần seed: chỉ đọc.
//
// Env: FLOP_SCOUT_ENDPOINTS (JSON mảng URL https, tối đa FLOP_SCOUT_MAX, mặc định 40, trần 200), FLOP_SCOUT_GENESIS,
//      FLOP_SCOUT_DRY=1 (chỉ kiểm image có đủ hàm SDK, không gọi mạng).
// Ra: mỗi endpoint một dòng JSON {endpoint, ok, account, genesis, model_hash, slug, ready, image, error?};
//     dòng cuối {"done": true}.
import { randomBytes } from "node:crypto";
import { cryptoWaitReady } from "@polkadot/util-crypto";

const env = process.env;
const out = (o) => console.log(JSON.stringify(o));
const bare = (h) => String(h || "").toLowerCase().replace(/^0x/, "");
const hexToU8a = (h) => Uint8Array.from(Buffer.from(bare(h), "hex"));

async function admission() {
  const sdk = await import("@flop-labs/sdk");
  for (const ns of [sdk, sdk.minerAdmission, sdk.computeChannel]) {
    if (ns && typeof ns.fetchSessionInfoProof === "function" && typeof ns.verifySessionInfoProof === "function"
        && typeof ns.modelIdentityHash === "function") return ns;
  }
  // SDK không xuất ra ở gốc: nạp thẳng file cạnh điểm vào của gói.
  const main = import.meta.resolve("@flop-labs/sdk");
  const ma = await import(new URL("./miner-admission.js", main).href);
  if (typeof ma.fetchSessionInfoProof !== "function" || typeof ma.verifySessionInfoProof !== "function"
      || typeof ma.modelIdentityHash !== "function") throw new Error("SDK thiếu hàm miner-admission");
  return ma;
}

function identity(w) {
  return {
    requestedSlug: w.requested_slug, registryModel: w.registry_model, registryVersion: w.registry_version,
    modelHash: hexToU8a("0x" + bare(w.model_hash)), precision: w.precision,
    decodePolicyHash: hexToU8a("0x" + bare(w.decode_policy_hash)), measuredRoot: hexToU8a("0x" + bare(w.measured_root)),
    backendModelName: w.backend_model_name,
  };
}

const withTimeout = (p, ms) => Promise.race([p, new Promise((_, rej) => setTimeout(() => rej(new Error("timeout")), ms))]);

const ma = await admission();
await cryptoWaitReady();
if (env.FLOP_SCOUT_DRY === "1") {
  out({ pieces: "ok" });
  out({ done: true });
  process.exit(0);
}
const gen = bare(env.FLOP_SCOUT_GENESIS);
let list = [];
try { list = JSON.parse(env.FLOP_SCOUT_ENDPOINTS || "[]"); } catch { list = []; }
const maxN = Math.max(1, Math.min(200, Number(env.FLOP_SCOUT_MAX || 40)));
list = [...new Set(list.filter((u) => typeof u === "string" && /^https:\/\/[a-z0-9.-]+(:[0-9]{2,5})?$/.test(u)))].slice(0, maxN);

// 8 endpoint cùng lúc (mỗi cái tối đa 30 s): 120 endpoint ~ 8 phút thay vì ~1 giờ nếu hỏi lần lượt.
const queue = [...list];
const worker = async () => { for (let ep = queue.shift(); ep; ep = queue.shift()) await probeOne(ep); };
async function probeOne(ep) {
  const challenge = randomBytes(32);
  try {
    const p = await withTimeout(ma.fetchSessionInfoProof(ep, challenge), 30_000);
    const w = p && p.model_identity;
    let ok = false;
    if (w && typeof w === "object") {
      const v = ma.verifySessionInfoProof(p, {
        challenge: Uint8Array.from(challenge), genesisHash: hexToU8a("0x" + gen),
        account: hexToU8a("0x" + bare(p.account_id)), enclaveKey: hexToU8a("0x" + bare(p.enclave_key)),
        modelIdentityHash: ma.modelIdentityHash(identity(w)),
      });
      ok = v !== undefined;
    }
    out({ endpoint: ep, ok, account: bare(p && p.account_id), genesis: bare(p && p.genesis_hash) === gen,
          model_hash: bare(w && w.model_hash), slug: String((w && w.registry_model) || "").slice(0, 80),
          ready: !!(p && p.ready === true), image: String((p && p.image && p.image.version) || "").slice(0, 40) });
  } catch (e) {
    out({ endpoint: ep, ok: false, error: String((e && e.message) || e).slice(0, 120) });
  }
}
await Promise.all(Array.from({ length: Math.min(8, list.length) }, worker));
out({ done: true });
process.exit(0);
