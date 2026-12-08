// flopd chain helper: small, targeted compute-channel reads, and refunds of our own expired channels.
// (The FLOP CLI's `channel list` scans every channel on the network, too heavy for a 512 MB machine.)
//
//   node flopd/channels.mjs capacity <wss> <genesis> <miner> [...]             -> {"miners":{<miner>:{fits,reason}}}
//   node flopd/channels.mjs inspect  <wss> <genesis> <address> <channel> [...] -> {"channels":[{id,state,action,...}]}
//   node flopd/channels.mjs reclaim  <wss> <genesis> <keystore.json> <channel> -> {"refunded","tx"}
//
// Only `reclaim` signs, and the only call it can make is computeChannel.timeout on a channel this wallet
// paid for, after its deadline: the escrow goes back to the wallet. Password: FLOP_KEY_PASSWORD.
import { createRequire } from "node:module";
import { readFileSync, writeSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(path.join(here, "..", "tools", "flop-cli", "package.json"));
const { ApiPromise, WsProvider } = require("@polkadot/api");
const { Keyring } = require("@polkadot/keyring");

const [cmd, url, genesis, ...args] = process.argv.slice(2);
const finish = (o, code = 0) => { writeSync(1, JSON.stringify(o) + "\n"); process.exit(code); };
const big = (v) => BigInt(v.toString());

async function inspect(at, block, owner, id) {
  const raw = await at.query.computeChannel.channels(id);
  if (raw.isEmpty || raw.isNone) return { id, state: "Closed", action: "done" };
  const c = raw.isSome ? raw.unwrap() : raw;
  const state = c.state.type ?? c.state.toString();
  const deadline = big(c.openedAt) + big(c.sla.maxDuration);
  let action = "wait";
  if (state === "Closed") action = "done";
  else if (c.agent.toString() !== owner) action = "not_ours";
  else if (["Open", "PendingAck"].includes(state) && block > deadline) action = "timeout";
  return { id, state, action, deadline: Number(deadline), block: Number(block) };
}

async function capacity(api, hash, miners) {
  const { pathToFileURL } = await import("node:url");
  const file = path.join(here, "..", "tools/flop-cli/node_modules/@flop-labs/sdk/dist/compute-channel/capacity-reservation.js");
  const { readMinerCapacity } = await import(pathToFileURL(file).href);
  const out = {};
  for (const m of miners) {
    try {
      const c = await readMinerCapacity(api, m, hash);
      out[m] = c ? { fits: c.fits, reason: c.reason ?? null } : { fits: null, reason: "unsupported" };
    } catch (e) {
      out[m] = { fits: null, reason: String(e?.message || e).slice(0, 120) };
    }
  }
  return out;
}

function submit(api, pair, id) {
  return new Promise((resolve, reject) => {
    api.tx.computeChannel.timeout(id).signAndSend(pair, { nonce: -1 }, (r) => {
      if (r.dispatchError) {
        const e = r.dispatchError;
        const m = e.isModule ? api.registry.findMetaError(e.asModule) : null;
        reject(new Error(m ? `${m.section}.${m.name}` : e.toString()));
      } else if (r.status.isFinalized) {
        const ev = r.events.find(({ event }) => event.section === "computeChannel" && event.method === "TimedOutRefunded");
        if (!ev) return reject(new Error("finalized without a TimedOutRefunded event"));
        const refunded = ev.event.data.refunded ?? ev.event.data[1];
        resolve({ refunded: Number(big(refunded)) / 1e18, tx: r.txHash.toHex() });
      } else if (r.isError) reject(new Error(`transaction ${r.status.type}`));
    }).catch(reject);
  });
}

try {
  if (!["capacity", "inspect", "reclaim"].includes(cmd) || !args.length) throw new Error("usage: see the top of channels.mjs");
  const provider = new WsProvider(url, 2500, {}, 30_000);
  const api = await ApiPromise.create({ provider, noInitWarn: true });
  if (api.genesisHash.toHex() !== genesis) throw new Error("genesis hash mismatch: refusing this RPC");
  const hash = await api.rpc.chain.getFinalizedHead();
  if (cmd === "capacity") finish({ miners: await capacity(api, hash, args) });
  const at = await api.at(hash);
  const block = big((await api.rpc.chain.getHeader(hash)).number);
  if (cmd === "inspect") {
    const [owner, ...ids] = args;
    const channels = [];
    for (const id of ids) channels.push(await inspect(at, block, owner, id));
    finish({ channels });
  }
  const [file, id] = args;
  const json = JSON.parse(readFileSync(file, "utf8"));
  const pair = new Keyring({ type: json?.encoding?.content?.[1] || "sr25519", ss58Format: 42 }).addFromJson(json);
  const info = await inspect(at, block, pair.address, id);
  if (info.action !== "timeout") throw new Error(`not refundable: ${info.state}/${info.action}`);
  pair.decodePkcs8(process.env.FLOP_KEY_PASSWORD || "");
  finish(await submit(api, pair, id));
} catch (e) {
  finish({ error: String(e?.message || e).slice(0, 300) }, 1);
}
