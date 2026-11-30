const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("Gmail.gs", "utf8");

function scenario({ available = true, start = "100", failFirst = false } = {}) {
  const sent = [];
  let released = 0;
  const sandbox = {
    PropertiesService: { getScriptProperties: () => ({ getProperty: () => start }) },
    LockService: { getScriptLock: () => ({
      tryLock: () => available, releaseLock: () => { released++; }
    }) },
    Logger: { log() {} },
  };
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  sandbox.getEmails_ = () => [50, 150, 200].map(n => ({
    getDate: () => new Date(n), id: n
  }));
  sandbox.sendToBot_ = (message, isTest) => {
    assert.equal(isTest, false);
    sent.push(message.id);
    if (failFirst && message.id === 150) throw new Error("synthetic outage");
  };
  return { run: () => sandbox.checkMail(), sent, released: () => released };
}

test("old mail is skipped; a failed delivery does not block newer mail", () => {
  const s = scenario({ failFirst: true });
  assert.throws(s.run, /Не доставлено писем: 1/);
  assert.deepEqual(s.sent, [150, 200]);
  assert.equal(s.released(), 1);
});

test("overlapping trigger returns without sending", () => {
  const s = scenario({ available: false });
  s.run();
  assert.deepEqual(s.sent, []);
  assert.equal(s.released(), 0);
});

test("invalid start time fails closed and releases lock", () => {
  const s = scenario({ start: "bad" });
  assert.throws(s.run, /MAIL_START_AT/);
  assert.deepEqual(s.sent, []);
  assert.equal(s.released(), 1);
});
