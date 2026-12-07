/* ==========================================================================
   Approve and reject without leaving the queue (ui-ux.md 7.4).

   <form data-inplace> is sent with fetch. The server answers {ok, message, location}
   instead of redirecting (see _inplace_reply in main.py, no route changes needed),
   and the row is refreshed from the page at `location`, so its markup is always the
   server's own: a decided request leaves the list, a changed one is replaced.
   The sidebar badges and any [data-live] counter are refreshed from the same page.

   Without JavaScript, or where fetch is missing, the form simply posts as before.
   ========================================================================== */
(function () {
  "use strict";

  if (!window.fetch || !window.DOMParser || !window.FormData) return;

  function all(selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  }

  function rowOf(form) {
    if (form.dataset.rowOf) return document.getElementById(form.dataset.rowOf);
    return form.closest("tr[id], [data-anchor-row][id]");
  }

  function landable(el) {
    return !!el && !!el.id && !el.hidden && !el.classList.contains("hidden") &&
      !el.classList.contains("detail-row") && !el.hasAttribute("data-belongs-to");
  }

  function neighbour(row) {
    var near = row.nextElementSibling;
    while (near && !landable(near)) near = near.nextElementSibling;
    if (near) return near;
    near = row.previousElementSibling;
    while (near && !landable(near)) near = near.previousElementSibling;
    return near;
  }

  function firstControl(el) {
    return el && el.querySelector("button:not([disabled]), a[href], select, input:not([type=hidden])");
  }

  /* ui-ux.md 10: after an in-place action focus goes to the message, so it is read out;
     one Tab from there lands on the row you would work on next (Phase 2 kept you there). */
  function focusMessage(box, next) {
    if (box.__tabTo) box.removeEventListener("keydown", box.__tabTo);
    box.__tabTo = function (event) {
      if (event.key !== "Tab" || event.shiftKey) return;
      box.removeEventListener("keydown", box.__tabTo);
      box.__tabTo = null;
      if (next && next.isConnected) { event.preventDefault(); next.focus(); }
    };
    box.addEventListener("keydown", box.__tabTo);
    box.focus();
  }

  /* One message line above the table the row sits in. */
  function messageBox(row, form) {
    var start = (row && row.isConnected) ? row : form;
    var anchor = start.closest(".table-wrap") || start.closest(".card") || start.closest("form") || start;
    var box = anchor.previousElementSibling;
    if (!box || !box.classList.contains("inplace-msg")) {
      box = document.createElement("div");
      box.tabIndex = -1;
      anchor.parentNode.insertBefore(box, anchor);
    }
    return box;
  }

  function say(box, text, ok) {
    box.className = "inplace-msg alert " + (ok ? "alert-ok" : "alert-err");
    box.setAttribute("role", ok ? "status" : "alert");
    box.textContent = text;
  }

  function busy(form, on) {
    if (on) form.dataset.busy = "1"; else delete form.dataset.busy;
    all("button", form).forEach(function (button) {
      button.disabled = on;
      button.classList.toggle("is-busy", on);
    });
  }

  function partsOf(id, root) {
    return all('[data-belongs-to="' + id + '"]', root);
  }

  function refreshCounts(doc) {
    all("[data-live][id]").forEach(function (el) {
      var fresh = doc.getElementById(el.id);
      if (fresh) el.innerHTML = fresh.innerHTML;
    });
    var badges = {};
    all("nav.nav a[href]", doc).forEach(function (link) {
      var badge = link.querySelector(".badge-count");
      badges[link.getAttribute("href")] = badge ? badge.textContent : "";
    });
    all("nav.nav a[href]").forEach(function (link) {
      var href = link.getAttribute("href");
      if (!(href in badges)) return;
      var badge = link.querySelector(".badge-count");
      if (!badges[href]) {
        if (badge) badge.parentNode.removeChild(badge);
        return;
      }
      if (!badge) {
        badge = document.createElement("em");
        badge.className = "badge-count";
        link.appendChild(badge);
      }
      badge.textContent = badges[href];
    });
  }

  function dropRow(row, then) {
    var parts = partsOf(row.id);
    var gone = function () {
      parts.concat([row]).forEach(function (el) { if (el.parentNode) el.parentNode.removeChild(el); });
      then();
    };
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) { gone(); return; }
    row.classList.add("inplace-leaving");
    window.setTimeout(gone, 280);
  }

  function emptyState(body, columns) {
    if (all("tr", body).some(landable)) return;
    var tr = document.createElement("tr");
    var td = document.createElement("td");
    td.colSpan = columns || 1;
    td.className = "empty-state";
    td.textContent = "Nothing waiting. All caught up.";
    tr.appendChild(td);
    body.appendChild(tr);
  }

  /* Bring the row (and its helper rows) in line with the page the server sent us to. */
  function settle(row, doc, box) {
    refreshCounts(doc);
    if (!row || !row.id) return;
    var fresh = doc.getElementById(row.id);
    if (fresh) {
      partsOf(row.id).forEach(function (el) { el.parentNode.removeChild(el); });
      var replacement = document.importNode(fresh, true);
      row.parentNode.replaceChild(replacement, row);
      var after = replacement;
      partsOf(fresh.id, doc).forEach(function (part) {
        var copy = document.importNode(part, true);
        after.parentNode.insertBefore(copy, after.nextSibling);
        after = copy;
      });
      replacement.classList.add("inplace-updated");
      focusMessage(box, firstControl(replacement));
      return;
    }
    var next = neighbour(row);
    var body = row.parentNode;
    var table = row.closest("table");
    var columns = table && table.tHead && table.tHead.rows[0] ? table.tHead.rows[0].cells.length : 1;
    dropRow(row, function () {
      if (body && body.tagName === "TBODY") emptyState(body, columns);
      var bulkItem = body && body.querySelector("input[data-bulk-item]");
      if (bulkItem) bulkItem.dispatchEvent(new Event("change", { bubbles: true }));  // recount the bulk bar
      focusMessage(box, firstControl(next));
    });
  }

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (event.defaultPrevented || !form || !form.matches || !form.matches("form[data-inplace]")) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    var submitter = event.submitter && event.submitter.form === form ? event.submitter : null;
    var body = new FormData(form);
    if (submitter && submitter.name) body.append(submitter.name, submitter.value);
    var row = rowOf(form);
    var dialog = form.closest("dialog");
    busy(form, true);

    fetch(form.action, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      headers: { "X-HRMS-Inplace": "1", "Accept": "application/json" },
    }).then(function (response) {
      var type = response.headers.get("content-type") || "";
      if (type.indexOf("application/json") !== -1) return response.json();
      // Not an in-place answer (a permission page, a server error): say so plainly.
      if (response.status === 403) throw new Error("You do not have permission to do this.");
      if (response.ok) { window.location.reload(); return null; }
      throw new Error("That did not go through. Reload the page and try again.");
    }).then(function (data) {
      if (!data) return null;
      if (dialog && dialog.open) dialog.close();
      var box = messageBox(row, form);
      if (!data.ok) {
        say(box, data.message || "That did not go through.", false);
        box.focus();
        busy(form, false);
        return null;
      }
      say(box, data.message || "Done.", true);
      if (!data.location) { busy(form, false); return null; }
      return fetch(data.location, { credentials: "same-origin" })
        .then(function (page) { return page.ok ? page.text() : Promise.reject(new Error("reload")); })
        .then(function (html) {
          settle(row, new DOMParser().parseFromString(html, "text/html"), box);
        })
        .catch(function () {
          // The action is done; only the refresh failed. Show the real page.
          window.location.reload();
        });
    }).catch(function (error) {
      var box = messageBox(row, form);
      var offline = navigator.onLine === false || error instanceof TypeError;
      say(box, offline ? "You are offline. Nothing was changed." : error.message, false);
      box.focus();
      busy(form, false);
    });
  });
})();
