// `hs-code test isolation-bisect` renders this beside the run, outside the project: the
// repo's own vitest config with a sequencer that runs exactly the files of HS_ORDER, in
// that order, and appends what it handed back to HS_ORDER_OUT (one JSON line per sort).
// The import line below is replaced with the config's absolute path, or `const user = {};`.
import user from "__HS_USER_CONFIG__";
import fs from "node:fs";

const order = JSON.parse(process.env.HS_ORDER || "[]");
const rank = new Map(order.map((f, i) => [f, i]));
const id = (s) => s.moduleId ?? s[1];

class Ordered {
  constructor() {}
  async shard(specs) {
    return specs;
  }
  async sort(specs) {
    const out = [...specs].filter((s) => rank.has(id(s))).sort((a, b) => rank.get(id(a)) - rank.get(id(b)));
    if (process.env.HS_ORDER_OUT) {
      fs.appendFileSync(process.env.HS_ORDER_OUT, JSON.stringify(out.map(id)) + "\n");
    }
    return out;
  }
}

const u = (await (typeof user === "function" ? user({ mode: "test", command: "serve" }) : user)) || {};
const t = u.test || {};
export default { ...u, test: { ...t, sequence: { ...(t.sequence || {}), sequencer: Ordered } } };
