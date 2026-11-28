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

  const api = { resetQueueSearchPage, queuePageOffset, clampQueuePage };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.RiskLensQueuePagination = api;
})(globalThis);
