(function () {
  "use strict";

  const onlineCount = document.getElementById("online-count");
  const api = window.APP_CONFIG?.API_BASE;
  if (onlineCount && api) {
    const countFormat = new Intl.NumberFormat();
    let onlineTimer;
    let refreshing = false;

    async function refreshOnlineCount() {
      clearTimeout(onlineTimer);
      if (document.hidden || refreshing) return;
      refreshing = true;
      try {
        const response = await fetch(`${api}/online-count`);
        if (!response.ok) throw new Error("Online count unavailable");
        const { count } = await response.json();
        if (!Number.isSafeInteger(count) || count < 0) throw new Error("Invalid online count");
        onlineCount.textContent = `${countFormat.format(count)} online`;
        onlineCount.hidden = count < 10;
      } catch {
        onlineCount.hidden = true;
      } finally {
        refreshing = false;
        if (!document.hidden) onlineTimer = setTimeout(refreshOnlineCount, 5000);
      }
    }

    document.addEventListener("visibilitychange", refreshOnlineCount);
    refreshOnlineCount();
  }

  try {
    const token = localStorage.getItem("token");
    if (!token || !localStorage.getItem("username")) return;
    const claims = JSON.parse(atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    if (!(claims.exp * 1000 > Date.now())) return;

    const chat = document.getElementById("home-chat");
    chat.href = "/console";
    chat.textContent = "Open chats";
  } catch {
    // The guest links also work when local storage cannot be read.
  }
})();
