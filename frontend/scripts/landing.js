(function () {
  "use strict";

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
