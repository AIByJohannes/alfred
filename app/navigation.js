(() => {
  const settingsPath = "__ALFRED_SETTINGS_PATH__";
  const currentPage = () =>
    window.location.pathname.replace(/\/$/, "").endsWith(settingsPath) ? "settings" : "chat";

  function renderPage() {
    document.documentElement.dataset.alfredPage = currentPage();
  }

  window.alfredNavigate = (page) => {
    if (page !== currentPage()) {
      const url = new URL(window.location.href);
      const currentPath = url.pathname.replace(/\/$/, "");
      url.pathname = page === "settings"
        ? currentPath + settingsPath
        : currentPath.slice(0, -settingsPath.length) + "/";
      window.history.pushState(null, "", url);
    }
    renderPage();
    return [];
  };

  window.addEventListener("popstate", renderPage);
  renderPage();
})();
