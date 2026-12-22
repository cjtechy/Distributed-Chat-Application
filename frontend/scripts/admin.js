(function () {
  "use strict";

  var API_BASE = window.APP_CONFIG && window.APP_CONFIG.API_BASE;
  if (!API_BASE) return;

  var adminUsername = "";
  var csrfToken = "";
  if (!/^guest_[0-9a-f]{24}$/.test(localStorage.getItem("username") || "")) {
    ["token", "username", "is_admin"].forEach(function (key) { localStorage.removeItem(key); });
  }
  var errorEl = document.getElementById("auth-error") || document.getElementById("error");
  var loginPanel = document.getElementById("login-panel");
  var dashboard = document.getElementById("dashboard");
  var loginForm = document.getElementById("login-form");
  var captcha = loginForm && window.setupSignInCaptcha(API_BASE);
  var passwordAction = document.getElementById("admin-password-action");
  var passwordDialog = document.getElementById("admin-password-dialog");
  var videoCalls = document.getElementById("admin-video-calls");
  var videoCallsStatus = document.getElementById("admin-video-calls-status");
  var savingVideoCalls = false;
  var chatsDialog = document.getElementById("admin-chats-dialog");
  var dashboardError = document.getElementById("admin-dashboard-error");
  var chatFeedback = document.getElementById("admin-chat-feedback");
  var refreshChatFeedback = document.getElementById("refresh-chat-feedback");
  var viewLinks = document.querySelectorAll("[data-admin-view]");

  function showError(text) {
    var inDashboard = document.body.classList.contains("admin-dash");
    if (dashboardError) {
      dashboardError.textContent = inDashboard ? text || "" : "";
      dashboardError.hidden = !inDashboard || !text;
    }
    if (errorEl) {
      errorEl.textContent = inDashboard ? "" : text || "";
      errorEl.classList.toggle("visible", !inDashboard && Boolean(text));
    }
  }

  function clearError() {
    showError("");
  }

  function setHtml(id, html) {
    var node = document.getElementById(id);
    if (node) node.innerHTML = html;
  }

  function panelState(text, tone) {
    return '<p class="admin-panel-state ' + (tone || "") + '">' + escapeHtml(text) + "</p>";
  }

  function setDashboardLoading() {
    if (chatFeedback) chatFeedback.textContent = "Loading feedback…";
    setHtml("admin-chat-comments", '<li class="empty">Loading feedback…</li>');
    setHtml(
      "stats",
      '<div class="stat-card is-loading"><b>...</b><span>Members</span></div>' +
        '<div class="stat-card is-loading"><b>...</b><span>Online</span></div>' +
        '<div class="stat-card is-loading"><b>...</b><span>Messages</span></div>' +
        '<div class="stat-card is-loading"><b>...</b><span>Admins</span></div>'
    );
    var health = document.getElementById("health");
    if (health) {
      health.className = "health";
      health.textContent = "Checking services...";
    }
    setHtml("online", '<li class="empty">Checking who is online...</li>');
    setHtml("members", panelState("Loading members..."));
    setHtml("messages", panelState("Loading recent messages..."));
  }

  function setMode(mode) {
    document.body.classList.toggle("admin-auth", mode === "login");
    document.body.classList.toggle("admin-dash", mode === "dash");
    if (loginPanel) loginPanel.classList.toggle("hidden", mode !== "login");
    if (dashboard) dashboard.classList.toggle("hidden", mode !== "dash");
  }

  function syncDashboardView() {
    var view = window.location.hash.slice(1);
    if (view === "admin-main") return;
    if (!["overview", "moderation", "settings"].includes(view)) view = "overview";
    viewLinks.forEach(function (link) {
      var selected = link.dataset.adminView === view;
      document.getElementById("admin-view-" + link.dataset.adminView).hidden = !selected;
      if (selected) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
  }

  function showLogin(message) {
    csrfToken = "";
    passwordAction.hidden = true;
    videoCalls.disabled = true;
    if (passwordDialog.open) passwordDialog.close();
    if (chatsDialog.open) chatsDialog.close();
    setMode("login");
    if (message) showError(message);
    if (captcha) captcha.start();
  }

  function showDashboard() {
    setMode("dash");
    clearError();
    syncDashboardView();
    var nameEl = document.getElementById("console-username");
    var storedName = adminUsername;
    if (nameEl && storedName) nameEl.textContent = storedName;
    var railAvatar = document.getElementById("rail-avatar");
    if (railAvatar && storedName) railAvatar.textContent = storedName.charAt(0).toUpperCase();
  }

  window.addEventListener("hashchange", syncDashboardView);

  function escapeHtml(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatTime(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleString([], {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  async function api(path, options) {
    options = options || {};
    var requestHeaders = {};
    if (options.method && options.method !== "GET") requestHeaders["X-CSRF-Token"] = csrfToken;
    if (options.body) requestHeaders["Content-Type"] = "application/json";
    var response = await fetch(API_BASE + path, Object.assign({ credentials: "include" }, options, { headers: requestHeaders }));
    var data = await response.json().catch(function () {
      return {};
    });
    if (!response.ok) {
      var detail = data.detail;
      var error = new Error(typeof detail === "string" ? detail : "Request failed");
      error.auth = response.status === 401;
      throw error;
    }
    return data;
  }

  async function loadSession() {
    var session = await api("/admin/session");
    adminUsername = session.username;
    csrfToken = session.csrf_token;
  }

  async function loadOverview() {
    var data = await api("/admin/overview");
    if (chatFeedback) {
      var feedback = data.chat_feedback;
      chatFeedback.textContent = feedback
        ? Number(feedback.positive).toLocaleString() + " thumbs up · " + Number(feedback.negative).toLocaleString() + " thumbs down"
        : "Feedback unavailable.";
    }
    passwordAction.hidden = !data.can_change_password;
    if (!savingVideoCalls && typeof data.video_calls_enabled === "boolean") {
      videoCalls.checked = data.video_calls_enabled;
      videoCalls.disabled = false;
    }
    setHtml(
      "stats",
      '<div class="stat-card"><b>' +
      data.members +
      "</b><span>Members</span></div>" +
      '<div class="stat-card"><b>' +
      data.online.count +
      "</b><span>Online now</span></div>" +
      '<div class="stat-card"><b>' +
      data.messages +
      "</b><span>Messages</span></div>" +
      '<div class="stat-card"><b>' +
      data.admins +
      "</b><span>Admins</span></div>"
    );

    var pg = data.postgres && data.postgres.connected;
    var rd = data.redis && data.redis.connected;
    var health = document.getElementById("health");
    if (health) {
      health.className = "health " + (pg && rd ? "ok" : "bad");
      health.textContent =
        "Postgres " +
        (pg ? "up" : "down") +
        " · Redis " +
        (rd ? "up" : "down") +
        " · write queue " +
        data.message_writer_queue;
    }

    var onlineInfo = data.online || {};
    var online = onlineInfo.users || [];
    setHtml(
      "online",
      online.length
        ? online.map(function (name) {
            return "<li>" + escapeHtml(name) + "</li>";
          }).join("")
        : '<li class="empty">Nobody is in a room right now</li>'
    );
  }

  async function loadWrittenFeedback() {
    var comments = await api("/admin/chat-feedback");
    if (!comments.length) {
      setHtml("admin-chat-comments", '<li class="empty">No written feedback yet.</li>');
      return;
    }
    setHtml(
      "admin-chat-comments",
      comments.map(function (comment) {
        return (
          "<li><p>" +
          escapeHtml(comment.feedback_text) +
          '</p><time datetime="' +
          escapeHtml(comment.created_at) +
          '">' +
          escapeHtml(formatTime(comment.created_at)) +
          "</time></li>"
        );
      }).join("")
    );
  }

  async function loadMembers() {
    var members = await api("/admin/members");
    if (!members.length) {
      setHtml("members", '<p class="empty">No members yet.</p>');
      return;
    }
    setHtml(
      "members",
      '<div class="admin-table-wrap"><table class="admin-table"><thead><tr><th>Name</th><th>Email</th><th>Joined</th><th></th></tr></thead><tbody>' +
      members
        .map(function (m) {
          var email = (m.email || "").trim();
          return (
            "<tr><td>" +
            escapeHtml(m.username) +
            (m.is_admin ? ' <span class="pill">Admin</span>' : "") +
            "</td><td class=\"admin-email\">" +
            (email ? escapeHtml(email) : "—") +
            "</td><td>" +
            formatTime(m.created_at) +
            '</td><td><div class="row-actions">' +
            '<button class="btn-ghost" type="button" data-role="' +
            escapeHtml(m.username) +
            '" data-admin="' +
            (m.is_admin ? "0" : "1") +
            '">' +
            (m.is_admin ? "Remove admin" : "Make admin") +
            "</button>" +
            '<button class="btn-danger" type="button" data-remove="' +
            escapeHtml(m.username) +
            '">Remove</button></div></td></tr>'
          );
        })
        .join("") +
      "</tbody></table></div>"
    );
  }

  async function loadMessages() {
    var messages = await api("/admin/messages");
    if (!messages.length) {
      setHtml("messages", '<p class="empty">No messages yet.</p>');
      return;
    }
    var newest = messages.slice().reverse();
    setHtml(
      "messages",
      '<div class="admin-table-wrap"><table class="admin-table"><thead><tr><th>From</th><th>Message</th><th>When</th><th></th></tr></thead><tbody>' +
      newest
        .map(function (m) {
          return (
            "<tr><td>" +
            escapeHtml(m.username) +
            '</td><td class="msg">' +
            escapeHtml(m.message) +
            "</td><td>" +
            formatTime(m.created_at) +
            '</td><td><button class="btn-danger" type="button" data-msg="' +
            m.id +
            '">Delete</button></td></tr>'
          );
        })
        .join("") +
      "</tbody></table></div>"
    );
  }

  async function loadDashboard() {
    showDashboard();
    setDashboardLoading();
    var authError = null;
    await Promise.all([
      loadOverview().catch(function (err) {
        if (err.auth) authError = err;
        else {
          if (chatFeedback) chatFeedback.textContent = "Feedback unavailable.";
          setHtml("stats", panelState(err.message || "Could not load overview.", "bad"));
          var health = document.getElementById("health");
          if (health) {
            health.className = "health bad";
            health.textContent = err.message || "Could not load health.";
          }
          setHtml("online", '<li class="empty">Online status unavailable</li>');
        }
      }),
      loadWrittenFeedback().catch(function (err) {
        if (err.auth) authError = err;
        else setHtml("admin-chat-comments", '<li class="empty bad">' + escapeHtml(err.message || "Could not load written feedback.") + "</li>");
      }),
      loadMembers().catch(function (err) {
        if (err.auth) authError = err;
        else setHtml("members", panelState(err.message || "Could not load members.", "bad"));
      }),
      loadMessages().catch(function (err) {
        if (err.auth) authError = err;
        else setHtml("messages", panelState(err.message || "Could not load messages.", "bad"));
      }),
    ]);
    if (authError) showLogin(authError.message);
  }

  if (refreshChatFeedback) {
    refreshChatFeedback.addEventListener("click", async function () {
      refreshChatFeedback.disabled = true;
      try {
        await loadWrittenFeedback();
      } catch (err) {
        if (err.auth) showLogin(err.message);
        else setHtml("admin-chat-comments", '<li class="empty bad">' + escapeHtml(err.message || "Could not load written feedback.") + "</li>");
      } finally {
        refreshChatFeedback.disabled = false;
      }
    });
  }

  document.getElementById("members").addEventListener("click", async function (event) {
    var btn = event.target.closest("button");
    if (!btn) return;
    try {
      if (btn.dataset.role) {
        await api("/admin/members/" + encodeURIComponent(btn.dataset.role), {
          method: "PATCH",
          body: JSON.stringify({ is_admin: btn.dataset.admin === "1" }),
        });
      }
      if (btn.dataset.remove) {
        var removeOk = window.appConfirm
          ? await window.appConfirm({
              title: "Remove member?",
              body: "Remove " + btn.dataset.remove + " from the community.",
              confirmLabel: "Remove",
              danger: true,
            })
          : confirm("Remove " + btn.dataset.remove + " from the community?");
        if (!removeOk) return;
        await api("/admin/members/" + encodeURIComponent(btn.dataset.remove), { method: "DELETE" });
      }
      await loadOverview();
      await loadMembers();
    } catch (err) {
      if (err.auth) showLogin(err.message);
      else showError(err.message);
    }
  });

  document.getElementById("messages").addEventListener("click", async function (event) {
    var btn = event.target.closest("button");
    if (!btn || !btn.dataset.msg) return;
    var deleteOk = window.appConfirm
      ? await window.appConfirm({
          title: "Delete message?",
          body: "This removes it for everyone in the community.",
          confirmLabel: "Delete",
          danger: true,
        })
      : confirm("Delete this message for everyone?");
    if (!deleteOk) return;
    try {
      await api("/admin/messages/" + btn.dataset.msg, { method: "DELETE" });
      await loadOverview();
      await loadMessages();
    } catch (err) {
      if (err.auth) showLogin(err.message);
      else showError(err.message);
    }
  });

  var chatControls = document.getElementById("admin-chats-controls");
  var chatContent = document.getElementById("admin-chats-content");
  var chatTitle = document.getElementById("admin-chats-title");
  var chatSummary = document.getElementById("admin-chats-summary");
  var chatStatus = document.getElementById("admin-chats-status");
  var backToChats = document.getElementById("admin-chats-back");
  var olderChats = document.getElementById("admin-chats-older");
  var endPair = document.getElementById("admin-end-pair");
  var activeChatId = null;
  var nextChatCursor = null;

  function monitoredChatName(chat) {
    return chat.is_direct ? chat.participants.join(" and ") || "Direct chat" : chat.name;
  }

  function chatMonitorError(err) {
    if (err.auth) showLogin(err.message);
    else chatStatus.textContent = err.message || "Could not load chat activity.";
  }

  async function loadChatMonitor(groupId, beforeId) {
    var path = "/admin/chats" + (groupId ? "/" + encodeURIComponent(groupId) : "");
    if (beforeId) path += "?before_id=" + encodeURIComponent(beforeId);
    chatControls.disabled = true;
    chatStatus.textContent = "Loading…";
    try {
      var data = await api(path);
      var chat = data.chat;
      activeChatId = chat ? chat.id : null;
      nextChatCursor = data.next_before_id;
      chatTitle.textContent = chat ? monitoredChatName(chat) : "Active chats";
      chatSummary.hidden = !chat;
      if (chat) chatSummary.textContent = "Expires " + formatTime(chat.expires_at) + " if there is no further activity.";
      backToChats.hidden = !chat;
      endPair.hidden = !chat || !chat.is_direct;
      olderChats.hidden = !nextChatCursor;
      chatStatus.textContent = "";

      if (chat) {
        var rows = data.messages.map(function (message) {
          var activity = message.call_status ? message.message + " · " + message.call_status : message.message;
          return "<tr><td>" + escapeHtml(message.username) + "</td><td>" + escapeHtml(activity) +
            "</td><td>" + escapeHtml(formatTime(message.created_at)) +
            '</td><td><button class="btn-danger" type="button" data-delete-chat-message="' +
            escapeHtml(message.id) + '">Delete</button></td></tr>';
        }).join("");
        chatContent.innerHTML = rows
          ? '<div class="admin-table-wrap"><table class="admin-table"><thead><tr><th>From</th><th>Activity</th><th>When</th><th></th></tr></thead><tbody>' + rows + "</tbody></table></div>"
          : '<p class="empty">No activity on this page.</p>';
      } else {
        var rooms = data.chats.map(function (room) {
          var kind = room.is_stranger ? "Stranger chat" : room.is_direct ? "Direct chat" : "Group";
          return "<tr><td>" + escapeHtml(monitoredChatName(room)) + "</td><td>" + kind +
            "</td><td>" + escapeHtml(formatTime(room.expires_at)) +
            '</td><td><button class="btn-ghost" type="button" data-monitor-chat="' +
            escapeHtml(room.id) + '">View activity</button></td></tr>';
        }).join("");
        chatContent.innerHTML = rooms
          ? '<div class="admin-table-wrap"><table class="admin-table"><thead><tr><th>Chat</th><th>Type</th><th>Expires</th><th></th></tr></thead><tbody>' + rooms + "</tbody></table></div>"
          : '<p class="empty">No active chats on this page.</p>';
      }
      return true;
    } catch (err) {
      chatMonitorError(err);
      return false;
    } finally {
      chatControls.disabled = false;
    }
  }

  document.getElementById("open-admin-chats").addEventListener("click", function () {
    activeChatId = null;
    chatTitle.textContent = "Active chats";
    chatContent.textContent = "";
    chatSummary.hidden = backToChats.hidden = olderChats.hidden = endPair.hidden = true;
    chatsDialog.showModal();
    loadChatMonitor(null);
  });
  chatsDialog.addEventListener("cancel", function (event) {
    if (chatControls.disabled) event.preventDefault();
  });
  backToChats.addEventListener("click", function () { loadChatMonitor(null); });
  olderChats.addEventListener("click", function () { loadChatMonitor(activeChatId, nextChatCursor); });
  document.getElementById("admin-chats-refresh").addEventListener("click", function () {
    loadChatMonitor(activeChatId);
  });
  chatContent.addEventListener("click", async function (event) {
    var button = event.target.closest("button");
    if (!button || chatControls.disabled) return;
    if (button.dataset.monitorChat) {
      await loadChatMonitor(button.dataset.monitorChat);
    } else if (button.dataset.deleteChatMessage && window.confirm("Delete this message for everyone?")) {
      chatControls.disabled = true;
      chatStatus.textContent = "Deleting…";
      try {
        await api("/admin/messages/" + encodeURIComponent(button.dataset.deleteChatMessage), { method: "DELETE" });
        if (await loadChatMonitor(activeChatId)) chatStatus.textContent = "Message deleted.";
      } catch (err) {
        chatMonitorError(err);
      } finally {
        chatControls.disabled = false;
      }
    }
  });
  endPair.addEventListener("click", async function () {
    if (!activeChatId || chatControls.disabled ||
        !window.confirm("End this direct chat for both participants and delete its history?")) return;
    chatControls.disabled = true;
    chatStatus.textContent = "Ending chat…";
    try {
      await api("/admin/chats/" + encodeURIComponent(activeChatId), { method: "DELETE" });
      if (await loadChatMonitor(null)) chatStatus.textContent = "Direct chat ended.";
    } catch (err) {
      chatMonitorError(err);
    } finally {
      chatControls.disabled = false;
    }
  });

  var passwordForm = document.getElementById("admin-password-form");
  var passwordStatus = document.getElementById("admin-password-status");
  var closePassword = document.getElementById("close-admin-password");
  var savePassword = passwordForm.querySelector("[type='submit']");

  videoCalls.addEventListener("change", async function () {
    var enabled = videoCalls.checked;
    savingVideoCalls = true;
    videoCalls.disabled = true;
    videoCallsStatus.textContent = "Saving…";
    try {
      var result = await api("/admin/video-calls", {
        method: "PATCH",
        body: JSON.stringify({ enabled: enabled }),
      });
      videoCalls.checked = result.video_calls_enabled;
      videoCallsStatus.textContent = videoCalls.checked ? "Video calls enabled." : "Video calls disabled.";
    } catch (err) {
      videoCalls.checked = !enabled;
      if (err.auth) showLogin(err.message);
      else videoCallsStatus.textContent = err.message || "Could not update video calls.";
    } finally {
      savingVideoCalls = false;
      videoCalls.disabled = dashboard.classList.contains("hidden");
    }
  });

  document.getElementById("open-admin-password").addEventListener("click", function () {
    passwordForm.reset();
    passwordStatus.textContent = "";
    passwordDialog.showModal();
  });
  closePassword.addEventListener("click", function () {
    passwordDialog.close();
  });
  passwordDialog.addEventListener("cancel", function (event) {
    if (savePassword.disabled) event.preventDefault();
  });
  passwordDialog.addEventListener("close", function () {
    passwordForm.reset();
  });
  passwordForm.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (savePassword.disabled) return;
    var currentPassword = document.getElementById("admin-current-password");
    var newPassword = document.getElementById("admin-new-password");
    var confirmPassword = document.getElementById("admin-confirm-password");
    if (newPassword.value !== confirmPassword.value) {
      passwordStatus.textContent = "The new passwords do not match.";
      confirmPassword.focus();
      return;
    }
    savePassword.disabled = true;
    closePassword.disabled = true;
    passwordStatus.textContent = "Saving…";
    try {
      await api("/admin/password", {
        method: "PATCH",
        body: JSON.stringify({
          current_password: currentPassword.value,
          new_password: newPassword.value,
        }),
      });
      passwordForm.reset();
      showLogin("Password changed. Sign in again with your new password.");
    } catch (err) {
      if (err.auth) showLogin(err.message);
      else passwordStatus.textContent = err.message || "Could not change the password.";
    } finally {
      closePassword.disabled = false;
      savePassword.disabled = false;
    }
  });

  if (loginForm) {
    loginForm.addEventListener("submit", async function (event) {
      event.preventDefault();
      var submit = loginForm.querySelector("[type='submit']");
      if (submit && submit.disabled) return;
      clearError();
      var captchaAnswer = captcha.takeAnswer();
      if (!captchaAnswer) {
        showError("Complete the CAPTCHA to sign in.");
        return;
      }
      if (submit) submit.disabled = true;
      try {
        var response = await fetch(API_BASE + "/login", {
          method: "POST",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            username: document.getElementById("login-username").value.trim(),
            password: document.getElementById("login-password").value,
            ...captchaAnswer,
          }),
        });
        var data = await response.json();
        if (!response.ok) {
          showError(typeof data.detail === "string" ? data.detail : "Sign in failed.");
          return;
        }
        if (!data.csrf_token) {
          showLogin("Admin session could not be started.");
          return;
        }
        try {
          await loadSession();
        } catch (err) {
          if (!err.auth) throw err;
          showLogin("The server accepted your sign-in, but the admin session could not be verified. If your browser blocks cross-site cookies, open the admin portal on a domain that shares the API’s site.");
          return;
        }
        await loadDashboard();
      } catch (err) {
        showError(err.message || "Sign in failed.");
      } finally {
        if (submit) submit.disabled = false;
        captcha.reset();
      }
    });
  }

  document.querySelectorAll("[data-toggle-password]").forEach(function (button) {
    button.addEventListener("click", function () {
      var input = document.getElementById(button.getAttribute("aria-controls"));
      if (!input) return;
      var show = input.type === "password";
      input.type = show ? "text" : "password";
      button.textContent = show ? "Hide" : "Show";
      button.setAttribute("aria-pressed", show ? "true" : "false");
    });
  });

  document.getElementById("console-logout").addEventListener("click", async function () {
    try {
      await api("/admin/logout", { method: "POST" });
      showLogin();
    } catch (err) {
      if (err.auth) showLogin();
      else showError(err.message);
    }
  });

  async function start() {
    try {
      await loadSession();
      await loadDashboard();
    } catch (err) {
      showLogin(err.auth ? "" : err.message);
    }
  }

  start();
})();
