// flopd signing helper. Runs under Node with the FLOP CLI's own @polkadot libraries.
//
//   node flopd/signer.mjs sign <keystore.json>     message hex on stdin -> {"address","signature"}
//   node flopd/signer.mjs check <keystore.json>    unlocks the keystore  -> {"address","type"}
//   node flopd/signer.mjs mnemonic                 a new 12-word phrase   -> {"mnemonic"}
//
// The keystore password comes from the FLOP_KEY_PASSWORD environment variable, never argv.
// Nothing secret is written to disk or logged; "mnemonic" output goes only to the caller.
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(path.join(here, "..", "tools", "flop-cli", "package.json"));
const { Keyring } = require("@polkadot/keyring");
const { cryptoWaitReady, mnemonicGenerate } = require("@polkadot/util-crypto");
const { u8aToHex, hexToU8a } = require("@polkadot/util");

const out = (o) => process.stdout.write(JSON.stringify(o) + "\n");
const fail = (msg) => { out({ error: msg }); process.exit(1); };

function unlock(file) {
  const json = JSON.parse(readFileSync(file, "utf8"));
  const type = json?.encoding?.content?.[1] || "sr25519";
  if (!["sr25519", "ed25519", "ecdsa"].includes(type)) fail(`unsupported key type ${type}`);
  const pair = new Keyring({ type, ss58Format: 42 }).addFromJson(json);
  try {
    pair.decodePkcs8(process.env.FLOP_KEY_PASSWORD || "");
  } catch {
    fail("wrong keystore password");
  }
  return { pair, type };
}

async function readStdin() {
  const chunks = [];
  for await (const c of process.stdin) chunks.push(c);
  return Buffer.concat(chunks).toString("utf8").trim();
}

await cryptoWaitReady();
const [cmd, file] = process.argv.slice(2);
try {
  if (cmd === "mnemonic") {
    out({ mnemonic: mnemonicGenerate(12) });
  } else if (cmd === "check" && file) {
    const { pair, type } = unlock(file);
    out({ address: pair.address, type });
  } else if (cmd === "sign" && file) {
    const hex = await readStdin();
    if (!/^0x[0-9a-fA-F]*$/.test(hex)) fail("message must be 0x-prefixed hex on stdin");
    const { pair } = unlock(file);
    out({ address: pair.address, signature: u8aToHex(pair.sign(hexToU8a(hex))) });
  } else {
    fail("usage: signer.mjs sign|check <keystore.json> | mnemonic");
  }
} catch (e) {
  fail(String(e?.message || e).slice(0, 300));
}
