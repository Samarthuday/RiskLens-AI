const test = require("node:test");
const assert = require("node:assert/strict");

const {
  clampQueuePage,
  loadQueuePage,
  parseQueuePage,
  queuePageOffset,
  searchQueue,
} = require("../public/queue-pagination.js");

test("search from page three requests offset zero and renders the matching transaction", async () => {
  const state = {
    page: "transactions", tablePage: 3, query: "one_unique_transaction", searchRequest: 0,
    transactions: [], total: 0, transactionFacets: { currencies: [], payment_types: [] },
  };
  const params = new URLSearchParams("q=previous&page=3");
  const requests = [];
  let rendered = false;
  const syncUrlState = () => params.set("page", String(state.tablePage));
  const transactionRequestUrl = () => {
    const request = new URLSearchParams({ q: state.query, offset: String(queuePageOffset(state.tablePage, 12)) });
    return `/api/v1/transactions?${request.toString()}`;
  };
  const api = async (url) => {
    requests.push(url);
    return { total: 1, items: [{ transaction_id: "one_unique_transaction" }] };
  };

  await searchQueue({
    state,
    syncUrlState,
    loadQueuePage: () => loadQueuePage({ state, api, transactionRequestUrl, syncUrlState, renderPage: () => { rendered = true; }, onError: assert.fail }),
  });

  assert.equal(requests.length, 1);
  assert.equal(new URLSearchParams(requests[0].split("?")[1]).get("offset"), "0");
  assert.equal(state.transactions[0].transaction_id, "one_unique_transaction");
  assert.equal(params.get("page"), "1");
  assert.equal(rendered, true);
});

test("out-of-range response clamps and refetches the corrected page", async () => {
  const state = {
    tablePage: 7, searchRequest: 0, transactions: [], total: 0,
    transactionFacets: { currencies: [], payment_types: [] },
  };
  const params = new URLSearchParams("page=7");
  const requests = [];
  let rendered = false;
  const syncUrlState = () => params.set("page", String(state.tablePage));
  const transactionRequestUrl = () => `/api/v1/transactions?offset=${queuePageOffset(state.tablePage, 12)}`;
  const api = async (url) => {
    requests.push(url);
    if (requests.length === 1) return { total: 25, items: [] };
    return { total: 25, items: [{ transaction_id: "page_three_record" }] };
  };

  await loadQueuePage({ state, api, transactionRequestUrl, syncUrlState, renderPage: () => { rendered = true; }, onError: assert.fail });

  assert.deepEqual(requests, ["/api/v1/transactions?offset=72", "/api/v1/transactions?offset=24"]);
  assert.equal(state.tablePage, 3);
  assert.equal(params.get("page"), "3");
  assert.equal(state.transactions[0].transaction_id, "page_three_record");
  assert.equal(rendered, true);
});

test("URL page values normalize to finite positive integers", () => {
  assert.equal(parseQueuePage("4"), 4);
  for (const value of ["abc", "NaN", "Infinity", "0", "-1", "2.5"]) assert.equal(parseQueuePage(value), 1);
  assert.equal(clampQueuePage(7, 25, 12), 3);
  assert.equal(clampQueuePage(7, 0, 12), 1);
});
