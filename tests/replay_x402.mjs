/** Compatibility test with the official SDKs. Local fixtures only, no wallet or network. */
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
if (!process.argv[2]) throw Error("Usage: node tests/replay_x402.mjs CAPTURES [DEPENDENCIES_DIR] [BUNDLE]");
const base = resolve(process.argv[2]);
const require = createRequire(resolve(process.argv[3] || ".", "package.json"));
const { x402MCPClient } = require("@x402/mcp");
const { x402Client } = require("@x402/core/client");
const { ExactEvmScheme } = require("@x402/evm/exact/client");
const { parsePaymentRequired, parsePaymentPayload } = require("@x402/core/schemas");
const { Client } = require("@modelcontextprotocol/sdk/client/index.js");
const { StdioClientTransport } = require("@modelcontextprotocol/sdk/client/stdio.js");
const { CallToolResultSchema } = require("@modelcontextprotocol/sdk/types.js");
const read = p => JSON.parse(readFileSync(join(base, p), "utf8"));
const fakeBuyer = new x402Client().register("eip155:8453", new ExactEvmScheme({
  address: "0x" + "11".repeat(20),
  async signTypedData(typed) {
    assert.equal(typed.domain.name, "USD Coin");
    assert.equal(typed.primaryType, "TransferWithAuthorization");
    assert.equal(Number(typed.domain.chainId), 8453);
    // Deliberately invalid dummy bytes, no key or wallet.
    return "0x" + "00".repeat(65);
  }
}));
const mcp = new Client({ name: "synthora-offline-replay", version: "1.0.0" });
const transport = new StdioClientTransport({
  command: "python3", args: ["-I", join(here, "replay_x402.py"), base,
    ...(process.argv[4] ? [resolve(process.argv[4])] : [])]
});
const relay = new x402MCPClient(mcp, fakeBuyer, { autoPayment: false });
const counts = { http: 0, mcpOriginal: 0, httpStrict: 0, relayDetected: 0, simulatedDeliveries: 0 };
const issues = [];
try {
  await relay.connect(transport);
  const { tools } = await relay.listTools();
  assert.equal(tools.length, 34);
  const published = read("mcp-list.body").result.tools;
  assert.deepEqual(tools.map(t => t.name).sort(), published.map(t => t.name).sort());
  const search = await mcp.callTool({ name: "synthora_search", arguments: {} });
  assert.equal(search.structuredContent.matches, 33);
  const files = readdirSync(join(base, "respuestas")).filter(f => f.endsWith(".json")).sort();
  assert.equal(files.length, 33);
  for (const file of files) {
    const { challenge, url, status } = read(join("respuestas", file));
    assert.equal(status, 402);
    counts.http++;
    const current = read(file === "defi-yields.json" ? "mcp-quote.body" : join("mcp-quotes", file));
    const original = CallToolResultSchema.parse(current.result);
    const match = search.structuredContent.tools.find(t => t.url === url);
    assert.ok(match);
    const { tool: name, example_input: args } = match;
    const remote = new x402MCPClient({ callTool: async () => original }, fakeBuyer, { autoPayment: false });
    if (await remote.getToolPaymentRequirements(name, args)) counts.mcpOriginal++;
    const parsed = parsePaymentRequired(challenge);
    if (parsed.success) counts.httpStrict++;
    else issues.push({ tool: name, issues: parsed.error.issues.map(i => i.path.join(".")) });
    const offer = await relay.getToolPaymentRequirements(name, args);
    assert.ok(offer, name);
    assert.equal(offer.resource.url, url);
    assert.equal(offer.accepts.length, 1);
    const accepted = offer.accepts[0];
    assert.equal(accepted.amount, match.amount_atomic);
    assert.equal(accepted.payTo, search.structuredContent.payTo);
    assert.equal(accepted.network, search.structuredContent.network);
    counts.relayDetected++;
    const payment = await fakeBuyer.createPaymentPayload(offer);
    assert.ok(parsePaymentPayload(payment).success);
    const delivered = await relay.callToolWithPayment(name, args, payment);
    assert.ok(!delivered.isError, name + " " + delivered.content[0]?.text);
    assert.equal(delivered.paymentResponse.success, true);
    assert.equal(delivered.paymentResponse.network, accepted.network);
    const data = JSON.parse(delivered.content[0].text).result;
    assert.equal(data.offline, true);
    assert.equal(data.url, url);
    const embedded = ["dnsdomain", "defi_llama_tvl_ranking"].includes(name);
    assert.deepEqual(embedded ? JSON.parse(data.body.input) : data.body, args);
    counts.simulatedDeliveries++;
  }
  assert.equal(counts.relayDetected, counts.http);
  assert.equal(counts.simulatedDeliveries, counts.http);
  console.log(JSON.stringify({ offline: true, counts, issues }, null, 2));
} finally {
  await relay.close();
}
