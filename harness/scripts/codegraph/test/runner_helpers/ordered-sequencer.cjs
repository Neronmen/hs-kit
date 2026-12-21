// `hs-code test isolation-bisect`'s jest `testSequencer`: runs exactly the files of HS_ORDER,
// in that order, and appends what it handed back to HS_ORDER_OUT (one JSON line per sort).
// Needs nothing from the project: jest loads it by absolute path.
const fs = require("node:fs");

const order = JSON.parse(process.env.HS_ORDER || "[]");
const rank = new Map(order.map((f, i) => [f, i]));

class OrderedSequencer {
  constructor() {}
  shard(tests) {
    return tests;
  }
  sort(tests) {
    const out = [...tests].filter((t) => rank.has(t.path)).sort((a, b) => rank.get(a.path) - rank.get(b.path));
    if (process.env.HS_ORDER_OUT) {
      fs.appendFileSync(process.env.HS_ORDER_OUT, JSON.stringify(out.map((t) => t.path)) + "\n");
    }
    return out;
  }
  allFailedTests(tests) {
    return tests;
  }
  cacheResults() {}
}

module.exports = OrderedSequencer;
