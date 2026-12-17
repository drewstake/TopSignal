const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { readBars, candles } = require("./preview-release.cjs");

test("preview accepts only numeric OHLCV samples and never passes through metadata", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ts-preview-"));
  const file = path.join(dir, "bars.json");
  try {
    for (const bad of [{ account: 1 }, [[1,2,3,4,5]], [[2,3,1,2,5,"owner"]], [["user",3,1,2,5]], []]) {
      fs.writeFileSync(file, JSON.stringify(bad));
      assert.throws(() => readBars(file));
    }
    fs.writeFileSync(file, "[[200,205,197,202,10]]");
    const rows = candles({ start: "2026-01-01", end: "2026-01-02", unit: "minute", unit_number: "5",
      contract_id: "fixture", limit: "1", include_partial_bar: "true" }, readBars(file));
    assert.equal(rows.length, 1);
    assert.equal(rows[0].close, 202);
    assert.equal(rows[0].live, false);
  } finally {
    fs.unlinkSync(file);
    fs.rmdirSync(dir);
  }
});
