const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../app/miniapp/app.js"), "utf8");
const start = source.indexOf("function amount(");
const end = source.indexOf("\nfunction text(", start);
const format = vm.runInNewContext(source.slice(start, end) + "\namount");
assert.equal(format("9007199254740993.23", "RUB"), "9 007 199 254 740 993,23 RUB");
assert.equal(format("100.005", "RUB"), "100,00 RUB");
assert.equal(format("100.015", "RUB"), "100,02 RUB");
assert.equal(format("-0.001", "RUB", true), "0,00 RUB");
assert.equal(format("-99.999", "RUB", true), "−100,00 RUB");
assert.equal(format("75.50617288", "RUB", true), "+75,51 RUB");
assert.equal(format("bad"), "—");
console.log("OK: exact monetary display, half-even rounding and sign handling");
