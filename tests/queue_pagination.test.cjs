const test = require("node:test");
const assert = require("node:assert/strict");

const { clampQueuePage, queuePageOffset, resetQueueSearchPage } = require("../public/queue-pagination.js");

test("searching from page three resets the request offset and URL page", () => {
  const state = { tablePage: 3 };
  const params = new URLSearchParams("q=previous&page=3");

  resetQueueSearchPage(state);
  params.set("q", "one_unique_transaction");
  params.set("page", String(state.tablePage));

  assert.equal(queuePageOffset(state.tablePage, 12), 0);
  assert.equal(params.get("page"), "1");
});

test("queue page clamps after matching records are deleted", () => {
  assert.equal(clampQueuePage(7, 25, 12), 3);
  assert.equal(clampQueuePage(7, 0, 12), 1);
  assert.equal(queuePageOffset(clampQueuePage(7, 25, 12), 12), 24);
});
