(function (root) {
  function resetQueueSearchPage(state) {
    state.tablePage = 1;
    return state.tablePage;
  }

  function queuePageOffset(page, pageSize) {
    return (Math.max(1, page) - 1) * pageSize;
  }

  function clampQueuePage(page, total, pageSize) {
    return Math.min(Math.max(1, page), Math.max(1, Math.ceil(total / pageSize)));
  }

  function parseQueuePage(value) {
    const page = Number(value);
    return Number.isSafeInteger(page) && page > 0 ? page : 1;
  }

  async function searchQueue({ state, syncUrlState, loadQueuePage }) {
    resetQueueSearchPage(state);
    syncUrlState();
    return loadQueuePage();
  }

  async function loadQueuePage({ state, api, transactionRequestUrl, syncUrlState, renderPage, onError }) {
    const requestId = ++state.searchRequest;
    try {
      let result = await api(transactionRequestUrl());
      if (requestId !== state.searchRequest) return;
      const lastPage = clampQueuePage(state.tablePage, result.total, 12);
      if (lastPage !== state.tablePage) {
        state.tablePage = lastPage;
        syncUrlState();
        result = await api(transactionRequestUrl());
        if (requestId !== state.searchRequest) return;
      }
      state.transactions = result.items;
      state.total = result.total;
      state.transactionFacets = result.facets || state.transactionFacets;
      syncUrlState();
      renderPage();
    } catch (error) {
      if (requestId === state.searchRequest) onError(error);
    }
  }

  const api = { resetQueueSearchPage, queuePageOffset, clampQueuePage, parseQueuePage, searchQueue, loadQueuePage };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.RiskLensQueuePagination = api;
})(globalThis);
