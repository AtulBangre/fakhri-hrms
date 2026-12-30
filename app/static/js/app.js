/* ==========================================================================
   Shared UI behaviour for the Fakhri HRMS (HR console).
   - slide-out navigation on phones
   - auto-dismissing flash messages
   - data-confirm guard on destructive forms
   - reusable webcam capture used by the face-enrolment card
   ========================================================================== */
(function () {
  "use strict";

  function $(selector, root) { return (root || document).querySelector(selector); }
  function $$(selector, root) { return Array.prototype.slice.call((root || document).querySelectorAll(selector)); }

  /* ---------------------------------------------------------------- printing */
  // <details class="menu">: one open at a time; a click outside or Escape closes it.
  document.addEventListener("click", function (event) {
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      if (!menu.contains(event.target) || event.target.closest(".menu-list a, .menu-list button")) menu.open = false;
    });
  });
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Escape") return;
    document.querySelectorAll("details.menu[open]").forEach(function (menu) {
      menu.open = false;
      var summary = menu.querySelector("summary");
      if (summary) summary.focus();
    });
  });

  // <button data-print> prints the page (payslips, statements, Form 16). Waits for the
  // document font so the printout uses the same typeface as the downloaded PDF.
  document.addEventListener("click", function (event) {
    if (!event.target.closest("[data-print]")) return;
    event.preventDefault();
    var go = function () { window.print(); };
    if (document.fonts && document.fonts.ready) {
      document.fonts.load('400 12px "Doc Sans"').then(function () { return document.fonts.ready; }).then(go, go);
    } else {
      go();
    }
  });

  /* ------------------------------------------------------------- navigation */
  function initDrawer() {
    function setOpen(open) {
      document.body.classList.toggle("drawer-open", open);
      var toggle = $("#menuToggle");
      if (toggle) toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
    function close() { setOpen(false); }

    document.addEventListener("click", function (event) {
      if (event.target.closest("#drawerBackdrop") || event.target.closest("[data-close-drawer]")) {
        event.preventDefault();
        close();
        return;
      }
      if (event.target.closest("#menuToggle")) {
        event.preventDefault();
        setOpen(!document.body.classList.contains("drawer-open"));
        return;
      }
      if (event.target.closest("[data-open-drawer]")) {
        event.preventDefault();
        setOpen(true);
        return;
      }
      if (event.target.closest("aside.drawer nav.nav a, aside.drawer a")) {
        close();
      }
    });

    document.addEventListener("touchstart", function (event) {
      if (event.target.closest("#drawerBackdrop") || event.target.closest("[data-close-drawer]")) {
        close();
      }
    }, { passive: true });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") close();
    });
    window.addEventListener("hashchange", close);
  }

  /* ------------------------------------------------------------ flash/errors */
  function initAlerts() {
    $$(".alert-ok").forEach(function (node) {
      // A message with an Undo button stays longer, and while the button has focus.
      var undo = node.classList.contains("has-undo");
      window.setTimeout(function () {
        if (undo && node.contains(document.activeElement)) return;
        node.style.transition = "opacity .4s ease";
        node.style.opacity = "0";
        window.setTimeout(function () { node.remove(); }, 450);
      }, undo ? 15000 : 7000);
    });
  }

  /* Styled "reason" dialog instead of window.prompt(): same look as the rest of the
     app, works in installed PWAs, and can be cancelled with Esc or the Cancel button.
     askReason({title, label, value, confirm, danger}, function (text) { ... })      */
  function askReason(options, done) {
    options = options || {};
    var dialog = document.createElement("dialog");
    dialog.className = "modal-dialog";
    dialog.style.cssText = "max-width:440px;width:92%;padding:0";
    dialog.innerHTML =
      '<form method="dialog">' +
        '<div class="modal-head"><h3></h3></div>' +
        '<div class="modal-body"><div class="field" style="margin:0">' +
          '<label for="ask-reason-text"></label>' +
          '<textarea id="ask-reason-text" rows="3" maxlength="500" style="width:100%"></textarea>' +
        '</div></div>' +
        '<div class="modal-foot" style="display:flex;gap:.5rem;justify-content:flex-end">' +
          '<button type="button" class="btn" data-cancel>Cancel</button>' +
          '<button type="submit" class="btn"></button>' +
        '</div>' +
      '</form>';
    $("h3", dialog).textContent = options.title || "Add a reason";
    $("label", dialog).textContent = options.label || "Reason (optional)";
    var text = $("textarea", dialog);
    text.value = options.value || "";
    var ok = $("button[type=submit]", dialog);
    ok.textContent = options.confirm || "Continue";
    ok.classList.add(options.danger ? "btn-danger" : "btn-primary");
    var answered = false;
    $("[data-cancel]", dialog).addEventListener("click", function () { dialog.close(); });
    $("form", dialog).addEventListener("submit", function () { answered = true; });
    dialog.addEventListener("close", function () {
      var value = text.value.trim();
      dialog.remove();
      if (answered) done(value);
    });
    document.body.appendChild(dialog);
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
      text.focus();
      text.select();
    } else {  // very old browsers
      dialog.remove();
      var fallback = window.prompt(options.title || "Reason", options.value || "");
      if (fallback !== null) done(fallback.trim());
    }
  }
  window.askReason = askReason;

  /* <form data-reason-prompt="Reject this request?" data-reason-field="reason"> */
  function initReasonPrompt() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.dataset || !form.dataset.reasonPrompt || form.dataset.reasonGiven) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      askReason({
        title: form.dataset.reasonPrompt,
        label: form.dataset.reasonLabel,
        confirm: form.dataset.reasonConfirm,
        danger: form.dataset.reasonDanger !== undefined,
      }, function (value) {
        var field = form.elements[form.dataset.reasonField || "reason"];
        if (field) field.value = value;
        form.dataset.reasonGiven = "1";
        if (typeof form.requestSubmit === "function") form.requestSubmit(); else form.submit();
        window.setTimeout(function () { delete form.dataset.reasonGiven; }, 0);
      });
    }, true);
  }

  /* Styled confirm instead of window.confirm(): the title names the action and the
     button repeats the verb ("Delete document"), so nobody has to read "OK" twice.
     askConfirm({title, body, action, cancel, danger}, function () { ... })          */
  var confirmCount = 0;
  function askConfirm(options, done, onCancel) {
    options = options || {};
    if (typeof HTMLDialogElement === "undefined") {  // very old browsers
      if (window.confirm([options.title, options.body].filter(Boolean).join("\n\n"))) done();
      else if (onCancel) onCancel();
      return;
    }
    confirmCount += 1;
    var titleId = "confirm-title-" + confirmCount;
    var bodyId = "confirm-body-" + confirmCount;
    var dialog = document.createElement("dialog");
    dialog.className = "modal-dialog confirm-dialog";
    dialog.setAttribute("aria-labelledby", titleId);
    dialog.innerHTML =
      '<form method="dialog">' +
        '<div class="modal-head"><h3></h3></div>' +
        '<div class="modal-body"><p class="confirm-body"></p></div>' +
        '<div class="modal-foot">' +
          '<button type="button" class="btn" data-cancel></button>' +
          '<button type="submit" class="btn" data-ok></button>' +
        '</div>' +
      '</form>';
    var title = $("h3", dialog);
    title.id = titleId;
    title.textContent = options.title || "Are you sure?";
    var body = $(".confirm-body", dialog);
    if (options.body) {
      body.id = bodyId;
      body.textContent = options.body;
      dialog.setAttribute("aria-describedby", bodyId);
    } else {
      $(".modal-body", dialog).remove();
    }
    var cancel = $("[data-cancel]", dialog);
    cancel.textContent = options.cancel || "Cancel";
    var ok = $("[data-ok]", dialog);
    ok.textContent = options.action || "Continue";
    ok.classList.add(options.danger ? "btn-danger" : "btn-primary");
    var answered = false;
    cancel.addEventListener("click", function () { dialog.close(); });
    $("form", dialog).addEventListener("submit", function () { answered = true; });
    dialog.addEventListener("close", function () {
      dialog.remove();
      if (answered) done();
      else if (onCancel) onCancel();
    });
    document.body.appendChild(dialog);
    dialog.showModal();
    // A destructive choice is never the default: Enter on a stray keypress cancels.
    (options.danger ? cancel : ok).focus();
  }
  window.askConfirm = askConfirm;

  var DANGER_WORDS = /\b(delete|remove|reject|disable|revoke|withdraw|unlink|cancel|sign out|write off|close|reset|clear|discard|lock|deactivate|run housekeeping)\b/i;

  function buttonLabel(button) {
    if (!button) return "";
    var text = (button.getAttribute("aria-label") || button.textContent || button.value || "").replace(/\s+/g, " ").trim();
    if (!/[A-Za-z]{2}/.test(text)) text = (button.getAttribute("title") || "").trim();  // icon-only buttons
    return /[A-Za-z]{2}/.test(text) ? text : "";
  }

  /* <form data-confirm="Delete this document?"
           data-confirm-body="The file is removed for good."   (optional)
           data-confirm-action="Delete document">              (optional, else the button's words) */
  function initConfirm() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.dataset || !form.dataset.confirm || form.dataset.confirmed) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      var submitter = event.submitter && event.submitter.form === form ? event.submitter : null;
      // "Run housekeeping now? This will remove …" becomes a title and a sentence.
      var text = form.dataset.confirm;
      var split = text.match(/^(.+?\?)\s+(.+)$/);
      var title = form.dataset.confirmTitle || (split ? split[1] : text);
      var body = form.dataset.confirmBody || (form.dataset.confirmTitle ? text : (split ? split[2] : ""));
      var action = form.dataset.confirmAction || buttonLabel(submitter || $("button[type=submit], button:not([type])", form)) || "Continue";
      var danger = form.hasAttribute("data-confirm-danger") ||
        !!(submitter && submitter.classList.contains("btn-danger")) || DANGER_WORDS.test(action + " " + title);
      askConfirm({ title: title, body: body, action: action, danger: danger }, function () {
        form.dataset.confirmed = "1";
        if (typeof form.requestSubmit === "function") form.requestSubmit(submitter || undefined); else form.submit();
        window.setTimeout(function () { delete form.dataset.confirmed; }, 0);
      });
    }, true);
  }

  /* ------------------------------------------------ refused forms (ui-ux.md 7.1)
     The server re-renders the page with a .form-errors summary at the top of the
     refused form. Here: put each message next to its field, refill what the template
     did not, open the dialog or panel the form sits in, and move focus to the summary. */
  function fieldNamed(form, name) {
    var el = form.elements[name];
    if (el && !el.tagName && el.length) el = el[0];  // radio group
    return el || null;
  }

  function refill(form, values) {
    var used = {};  // several text boxes may share a name: fill them in order
    $$("input, select, textarea", form).forEach(function (el) {
      if (!el.name || el.type === "hidden" || el.type === "file" || el.type === "password" ||
          el.type === "submit" || el.type === "button") return;
      var list = values[el.name];
      if (el.type === "checkbox" || el.type === "radio") {
        // a box left unticked is simply absent from the submission
        el.checked = !!list && list.indexOf(el.value) !== -1;
        return;
      }
      if (!list) return;
      if (el.tagName === "SELECT" && el.multiple) {
        $$("option", el).forEach(function (option) { option.selected = list.indexOf(option.value) !== -1; });
        return;
      }
      var index = used[el.name] || 0;
      if (index < list.length) el.value = list[index];
      used[el.name] = index + 1;
    });
  }

  function reveal(el) {
    for (var node = el; node && node !== document.body; node = node.parentElement) {
      if (node.tagName === "DIALOG" && !node.open && typeof node.showModal === "function") node.showModal();
      if (node.tagName === "DETAILS") node.open = true;
      if (node.classList && node.classList.contains("hidden")) node.classList.remove("hidden");
    }
  }

  function markErrors(form, errors) {
    Object.keys(errors).forEach(function (name) {
      var el = fieldNamed(form, name);
      if (!el) return;
      var id = "error-" + name.replace(/[^\w-]/g, "_");
      var note = document.getElementById(id) || document.createElement("p");
      note.id = id;
      note.className = "field-error";
      note.textContent = errors[name];
      var host = el.closest(".field") || el.parentNode;
      host.classList.add("has-error");
      host.appendChild(note);
      el.setAttribute("aria-invalid", "true");
      var described = (el.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean);
      if (described.indexOf(id) === -1) described.push(id);
      el.setAttribute("aria-describedby", described.join(" "));
      el.addEventListener("input", function () {
        el.removeAttribute("aria-invalid");
        host.classList.remove("has-error");
        note.remove();
      }, { once: true });
    });
  }

  function initFormFeedback() {
    var page = $('meta[name="hrms-page"]');
    if (page && page.content && window.history && window.history.replaceState) {
      // This page answered a POST. Show the page's own address, so a reload opens the
      // page instead of asking to send the form again, and return_to points at it.
      window.history.replaceState(null, "", page.content + window.location.hash);
    }
    $$(".form-errors[data-form-state]").forEach(function (box) {
      var form = box.closest("form");
      var state = {};
      try { state = JSON.parse(box.getAttribute("data-form-state")) || {}; } catch (e) { state = {}; }
      if (form) {
        if (form.dataset.serverFilled === undefined) refill(form, state.values || {});
        markErrors(form, state.errors || {});
      }
      reveal(box);
      box.focus({ preventScroll: true });
      box.scrollIntoView({ block: "center" });
      $$("a[data-field]", box).forEach(function (link) {
        link.addEventListener("click", function (event) {
          var field = form && fieldNamed(form, link.dataset.field);
          if (!field) return;
          event.preventDefault();
          reveal(field);
          field.focus();
        });
      });
    });
  }

  /* --------------------------------------------- unsaved changes (ui-ux.md 7.2)
     <form data-guard>: leaving with changes that were not saved asks first.        */
  function formSnapshot(form) {
    return $$("input, select, textarea", form).map(function (el) {
      if (!el.name || el.type === "hidden" || el.type === "file" || el.type === "password") return "";
      if (el.type === "checkbox" || el.type === "radio") return el.name + "=" + el.checked;
      if (el.tagName === "SELECT" && el.multiple) {
        return el.name + "=" + $$("option", el).map(function (o) { return o.selected ? 1 : 0; }).join("");
      }
      return el.name + "=" + el.value;
    }).join("\u0001");
  }

  function initUnsavedGuard() {
    var forms = $$("form[data-guard]");
    if (!forms.length) return;
    var leaving = false;
    forms.forEach(function (form) {
      var initial = formSnapshot(form);
      // A form shown again after an error holds work that is not saved yet.
      var refused = !!$(".form-errors", form);
      function check() { form.dataset.dirty = (refused || formSnapshot(form) !== initial) ? "1" : ""; }
      if (refused) form.dataset.dirty = "1";
      form.addEventListener("input", check);
      form.addEventListener("change", check);
      form.addEventListener("submit", function () { leaving = true; });
    });
    window.addEventListener("pageshow", function () { leaving = false; });
    function dirty() {
      return !leaving && forms.some(function (form) { return form.dataset.dirty === "1"; });
    }
    window.addEventListener("beforeunload", function (event) {
      if (!dirty()) return;
      event.preventDefault();
      event.returnValue = "";
    });
    document.addEventListener("click", function (event) {
      var link = event.target.closest ? event.target.closest("a[href]") : null;
      if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
          event.shiftKey || event.altKey || link.target === "_blank" || link.hasAttribute("download")) return;
      var href = link.getAttribute("href") || "";
      if (!href || href.charAt(0) === "#" || /^(javascript|mailto|tel):/i.test(href) || !dirty()) return;
      event.preventDefault();
      askConfirm({
        title: "Leave without saving?",
        body: "The changes on this page have not been saved.",
        action: "Leave page",
        cancel: "Keep editing",
        danger: true,
      }, function () {
        leaving = true;
        window.location.href = link.href;
      });
    }, true);
  }

  /* -------------------------------------------- filters apply on change (7.5)
     Choosing a department or a date in a filter bar applies it straight away. The
     Filter button stays only where there is free text to type (Enter also works).  */
  function initAutoFilters() {
    $$("form.filters, form[data-autofilter]").forEach(function (form) {
      if ((form.getAttribute("method") || "get").toLowerCase() !== "get") return;
      var hasText = !!$("input[type=search], input[type=text], input:not([type])", form);
      if (!hasText) {
        $$("button[type=submit], button:not([type])", form).forEach(function (button) {
          button.classList.add("auto-hidden");
        });
      }
      form.addEventListener("change", function (event) {
        var el = event.target;
        if (!el || !el.name) return;
        if (el.tagName === "SELECT" || /^(date|month|week|checkbox|radio)$/.test(el.type)) {
          if (typeof form.requestSubmit === "function") form.requestSubmit(); else form.submit();
        }
      });
    });
  }

  /* A slow network must not turn one tap into two submissions. */
  function initSubmitFeedback() {
    function release(form) {
      delete form.dataset.busy;
      $$(".is-busy", form).forEach(function (button) {
        button.classList.remove("is-busy");
        button.disabled = false;
      });
    }
    // Runs after every form's own handlers, so forms sent by script are skipped.
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (event.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
      if (form.dataset.busy) { event.preventDefault(); return; }
      form.dataset.busy = "1";
      var button = event.submitter || $("button[type=submit]", form);
      // Disabled on the next tick, or the browser would drop the button's own value.
      window.setTimeout(function () {
        if (button) { button.disabled = true; button.classList.add("is-busy"); }
      }, 0);
      // A response that downloads a file never leaves the page.
      window.setTimeout(function () { release(form); }, 15000);
    });
    // Coming back with the browser's Back button restores the page as it was left.
    window.addEventListener("pageshow", function () { $$("form[data-busy]").forEach(release); });
  }

  function initOfflineNotice() {
    var banner = document.createElement("div");
    banner.className = "offline-banner hidden";
    banner.setAttribute("role", "status");
    banner.textContent = "You are offline. Changes cannot be saved until you reconnect.";
    document.body.appendChild(banner);
    function setOnline(online) {
      banner.hidden = online;
      banner.classList.toggle("hidden", online);
    }
    function update() {
      if (navigator.onLine !== false) {
        setOnline(true);
        return;
      }
      // Verify actual connectivity against /healthz before showing offline banner
      fetch("/healthz", { method: "GET", cache: "no-store", credentials: "same-origin" })
        .then(function (res) { setOnline(!!(res && res.ok)); })
        .catch(function () { setOnline(false); });
    }
    window.addEventListener("online", update);
    window.addEventListener("offline", update);
    update();
  }

  /* Portal password: fill the box with a suggestion, and copy the saved one. */
  function initPasswordHelpers() {
    document.addEventListener("click", function (event) {
      var fill = event.target.closest("[data-fill-password]");
      if (fill) {
        var input = document.getElementById(fill.getAttribute("data-fill-password"));
        if (input) input.value = fill.getAttribute("data-value") || "";
        return;
      }
      var copy = event.target.closest("[data-copy-from]");
      if (!copy) return;
      var source = document.getElementById(copy.getAttribute("data-copy-from"));
      if (!source) return;
      function done(label) { copy.textContent = label; }
      // The clipboard API needs HTTPS or localhost; elsewhere ask for a manual copy.
      if (navigator.clipboard) {
        navigator.clipboard.writeText(source.textContent).then(function () { done("Copied"); }, function () { done("Select and copy it"); });
      } else {
        done("Select and copy it");
      }
    });
  }

  /* Late rules per department: rows to fill in, saved in the hidden text field. */
  function initLateRules() {
    document.querySelectorAll("input[data-late-rules]").forEach(function (store) {
      var rules, departments;
      try {
        rules = JSON.parse(store.value || "{}");
        departments = JSON.parse(store.getAttribute("data-departments") || "[]");
      } catch (e) { return; }  // leave the text box, so nothing is lost
      var MODES = [["", "Company rule"], ["none", "Record only"], ["lop_count_only", "Half-day pay cut after several late marks"],
        ["tiered_fine_only", "Fine by minutes late"], ["hybrid_both", "Fine and pay cut"]];
      var box = document.createElement("div");
      var add = document.createElement("button");
      add.type = "button"; add.className = "btn btn-sm"; add.textContent = "Add a department rule";
      function save() {
        var out = {};
        box.querySelectorAll(".rule-row").forEach(function (row) {
          var name = row.children[0].value;
          if (!name) return;
          var rule = Object.assign({}, rules[name] || {});
          if (row.children[1].value === "") delete rule.grace_minutes; else rule.grace_minutes = Number(row.children[1].value);
          if (row.children[2].value) rule.policy_mode = row.children[2].value; else delete rule.policy_mode;
          out[name] = rule;
        });
        store.value = JSON.stringify(out);
        store.dispatchEvent(new Event("change", { bubbles: true }));
      }
      function choice(options, value, label) {
        var el = document.createElement("select");
        el.setAttribute("aria-label", label);
        options.forEach(function (item) { el.add(new Option(item[1], item[0], false, item[0] === value)); });
        return el;
      }
      function addRow(name, rule) {
        var row = document.createElement("div"); row.className = "rule-row";
        var names = departments.indexOf(name) === -1 && name ? departments.concat([name]) : departments;
        row.appendChild(choice([["", "Department…"]].concat(names.map(function (d) { return [d, d]; })), name, "Department"));
        var grace = document.createElement("input");
        grace.type = "number"; grace.min = "0"; grace.max = "720"; grace.placeholder = "Grace (min)";
        grace.setAttribute("aria-label", "Grace minutes");
        grace.value = rule.grace_minutes === undefined ? "" : rule.grace_minutes;
        row.appendChild(grace);
        row.appendChild(choice(MODES, rule.policy_mode || "", "Late rule"));
        var remove = document.createElement("button");
        remove.type = "button"; remove.className = "btn btn-ghost"; remove.textContent = "Remove";
        remove.addEventListener("click", function () { row.remove(); save(); });
        row.appendChild(remove);
        row.addEventListener("change", function (event) { event.stopPropagation(); save(); });
        box.appendChild(row);
      }
      Object.keys(rules).forEach(function (name) { addRow(name, rules[name] || {}); });
      add.addEventListener("click", function () { addRow("", {}); });
      store.type = "hidden";
      store.after(box, add);
    });
  }

  /* Sidebar groups fold; the choice is kept on this device. The current page's group stays open. */
  function initNavGroups() {
    var KEY = "hrms_nav_closed";
    var closed = [];
    try { closed = JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { /* private mode */ }
    document.querySelectorAll("nav.nav").forEach(function (nav) {
      if (nav.querySelectorAll("a").length < 13) return;
      nav.querySelectorAll("div.nav-section").forEach(function (title) {
        var name = title.textContent.trim();
        var links = [];
        for (var el = title.nextElementSibling; el && !el.classList.contains("nav-section"); el = el.nextElementSibling) links.push(el);
        if (!links.length) return;
        var button = document.createElement("button");
        button.type = "button";
        button.className = title.className;
        button.textContent = name;
        title.replaceWith(button);
        function show(open) {
          button.setAttribute("aria-expanded", open ? "true" : "false");
          links.forEach(function (link) { link.hidden = !open; });
        }
        show(closed.indexOf(name) === -1 || links.some(function (link) { return link.classList.contains("active"); }));
        button.addEventListener("click", function () {
          var open = button.getAttribute("aria-expanded") !== "true";
          show(open);
          closed = closed.filter(function (item) { return item !== name; });
          if (!open) closed.push(name);
          try { localStorage.setItem(KEY, JSON.stringify(closed)); } catch (e) { /* private mode */ }
        });
      });
    });
  }

  /* --------------------------------------------- expandable table detail rows */
  function initRowToggles() {
    document.addEventListener("click", function (event) {
      var trigger = event.target.closest("[data-toggle-row]");
      if (!trigger) return;
      event.preventDefault();
      var row = document.getElementById(trigger.getAttribute("data-toggle-row"));
      if (!row) return;
      var open = row.classList.toggle("hidden") === false;
      trigger.setAttribute("aria-expanded", open ? "true" : "false");
      if (open) {
        var first = row.querySelector("input, select, textarea");
        if (first) first.focus();
      }
    });
  }

  /* -------------------------------------------- select-all + bulk action bar */
  function initBulk() {
    $$("[data-bulk]").forEach(function (scope) {
      var all = $("[data-bulk-all]", scope);
      var bar = $(".bulk-bar", scope);
      var counter = $("[data-bulk-count]", scope);
      function boxes() { return $$("input[data-bulk-item]", scope); }
      function sync() {
        var picked = boxes().filter(function (box) { return box.checked; });
        boxes().forEach(function (box) {
          var tr = box.closest("tr");
          if (tr) tr.classList.toggle("is-selected", box.checked);
        });
        if (bar) bar.classList.toggle("is-visible", picked.length > 0);
        if (counter) counter.textContent = picked.length;
        if (all) {
          all.checked = picked.length > 0 && picked.length === boxes().length;
          all.indeterminate = picked.length > 0 && picked.length < boxes().length;
        }
      }
      if (all) all.addEventListener("change", function () {
        boxes().forEach(function (box) { box.checked = all.checked; });
        sync();
      });
      scope.addEventListener("change", function (event) {
        if (event.target.matches("input[data-bulk-item]")) sync();
      });
      sync();
    });
  }

  /* --------------------------------------------------- photo upload resize */
  var UPLOAD_MAX_SIDE = 1280;

  /** Phone photos are often several MB. If anything fails, the original is sent. */
  function initImageDownscale() {
    document.querySelectorAll("form[data-downscale-image]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        var input = form.querySelector("input[type=file]");
        var file = input && input.files[0];
        if (form.dataset.resized || !file || !window.createImageBitmap || !window.DataTransfer) return;
        event.preventDefault();
        var send = function () { form.dataset.resized = "1"; form.requestSubmit(); };
        createImageBitmap(file).then(function (bitmap) {
          var scale = UPLOAD_MAX_SIDE / Math.max(bitmap.width, bitmap.height);
          if (scale >= 1) return send();
          var canvas = document.createElement("canvas");
          canvas.width = Math.round(bitmap.width * scale);
          canvas.height = Math.round(bitmap.height * scale);
          canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
          canvas.toBlob(function (blob) {
            if (blob) {
              var transfer = new DataTransfer();
              transfer.items.add(new File([blob], "face.jpg", { type: "image/jpeg" }));
              input.files = transfer.files;
            }
            send();
          }, "image/jpeg", 0.92);
        }).catch(send);
      });
    });
  }

  /* ------------------------------------------------------- webcam enrolment */
  function initFaceEnrolment(options) {
    var video = $("#enrolVideo");
    var canvas = $("#enrolCanvas");
    var placeholder = $("#enrolPlaceholder");
    var startBtn = $("#enrolStart");
    var captureBtn = $("#enrolCapture");
    var stopBtn = $("#enrolStop");
    var status = $("#enrolStatus");
    if (!video || !startBtn || !captureBtn) return;

    var stream = null;
    var facing = "user";

    function setStatus(message, kind) {
      if (!status) return;
      status.textContent = message || "";
      status.style.color = kind === "error" ? "#c91d1d" : kind === "ok" ? "#0f7b52" : "";
    }

    function stop() {
      if (stream) {
        stream.getTracks().forEach(function (track) { track.stop(); });
        stream = null;
      }
      video.classList.add("hidden");
      if (placeholder) placeholder.classList.remove("hidden");
      captureBtn.disabled = true;
      if (stopBtn) stopBtn.disabled = true;
      startBtn.disabled = false;
      setStatus("Camera stopped.");
    }

    function start() {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        setStatus("This browser cannot open the camera. Use the file upload instead.", "error");
        return;
      }
      setStatus("Starting camera…");
      navigator.mediaDevices.getUserMedia({
        video: { facingMode: facing, width: { ideal: 1280 }, height: { ideal: 960 } },
        audio: false
      }).then(function (mediaStream) {
        stream = mediaStream;
        video.srcObject = mediaStream;
        video.classList.remove("hidden");
        if (placeholder) placeholder.classList.add("hidden");
        captureBtn.disabled = false;
        if (stopBtn) stopBtn.disabled = false;
        startBtn.disabled = true;
        setStatus("Look straight at the camera, then capture.");
      }).catch(function (error) {
        setStatus("Camera blocked (" + error.name + "). Allow camera access, or upload a photo instead.", "error");
      });
    }

    function capture() {
      if (!stream || captureBtn.disabled) return;
      captureBtn.disabled = true;
      var width = video.videoWidth || 640;
      var height = video.videoHeight || 480;
      canvas.width = width;
      canvas.height = height;
      canvas.getContext("2d").drawImage(video, 0, 0, width, height);
      setStatus("Enrolling face…");

      canvas.toBlob(function (blob) {
        if (!blob) {
          captureBtn.disabled = false;
          setStatus("Could not read the frame — try again.", "error");
          return;
        }
        var data = new FormData();
        data.append("_csrf", options.csrf);
        data.append("image", blob, "enrolment.jpg");
        data.append("return_to", window.location.pathname + window.location.search);

        fetch(options.endpoint, {
          method: "POST",
          body: data,
          credentials: "same-origin",
          redirect: "follow"
        }).then(function (response) {
          if (!response.ok) {
            captureBtn.disabled = false;
            setStatus("Upload failed (HTTP " + response.status + ") — try again.", "error");
            return;
          }
          // The endpoint answers with a 303 back to the employee page.
          window.location.href = response.url || options.endpoint;
        }).catch(function () {
          captureBtn.disabled = false;
          setStatus("Upload failed — check the connection and try again.", "error");
        });
      }, "image/jpeg", 0.9);
    }

    startBtn.addEventListener("click", start);
    captureBtn.addEventListener("click", capture);
    if (stopBtn) stopBtn.addEventListener("click", stop);
    window.addEventListener("beforeunload", stop);
  }

  /* -------------------------------------- dynamic attendance form synchronizer */
  function initAttendanceForms() {
    function syncForm(form, preserveUserInputs) {
      var statusSelect = $("select[name='status']", form);
      if (!statusSelect) return;
      var status = statusSelect.value;
      var isToday = form.getAttribute("data-is-today") === "true";
      var shiftStart = form.getAttribute("data-shift-start") || "";
      var shiftEnd = form.getAttribute("data-shift-end") || "";
      var originalIn = form.getAttribute("data-original-in") || "";
      var originalOut = form.getAttribute("data-original-out") || "";

      var inInput = $("input[name='check_in']", form);
      var outInput = $("input[name='check_out']", form);
      var leaveSelect = $("select[name='leave_type']", form);
      var inField = inInput ? inInput.closest(".field") : null;
      var outField = outInput ? outInput.closest(".field") : null;
      var leaveField = leaveSelect ? leaveSelect.closest(".field") : null;
      var leaveLabel = leaveField ? $("label", leaveField) : null;

      if (status === "present") {
        if (inInput) {
          inInput.disabled = false;
          if (!preserveUserInputs && !inInput.value) {
            inInput.value = originalIn || shiftStart;
          }
          if (inField) inField.classList.remove("field-disabled");
        }
        if (outInput) {
          outInput.disabled = false;
          if (!preserveUserInputs && !outInput.value) {
            if (originalOut) {
              outInput.value = originalOut;
            } else if (!isToday) {
              outInput.value = shiftEnd;
            } else {
              outInput.value = "";
            }
          }
          if (outField) outField.classList.remove("field-disabled");
        }
        if (leaveSelect) {
          leaveSelect.value = "";
          leaveSelect.disabled = true;
          if (leaveField) leaveField.classList.add("field-disabled");
          if (leaveLabel) leaveLabel.textContent = "Leave type (N/A)";
        }
      } else if (status === "half_day") {
        if (inInput) {
          inInput.disabled = false;
          if (!preserveUserInputs && !inInput.value) {
            inInput.value = originalIn || shiftStart;
          }
          if (inField) inField.classList.remove("field-disabled");
        }
        if (outInput) {
          outInput.disabled = false;
          if (!preserveUserInputs && !outInput.value && originalOut) {
            outInput.value = originalOut;
          }
          if (outField) outField.classList.remove("field-disabled");
        }
        if (leaveSelect) {
          leaveSelect.disabled = false;
          if (leaveField) leaveField.classList.remove("field-disabled");
          if (leaveLabel) leaveLabel.textContent = "Leave deduction (half day)";
        }
      } else if (status === "absent") {
        if (inInput) {
          inInput.value = "";
          inInput.disabled = true;
          if (inField) inField.classList.add("field-disabled");
        }
        if (outInput) {
          outInput.value = "";
          outInput.disabled = true;
          if (outField) outField.classList.add("field-disabled");
        }
        if (leaveSelect) {
          leaveSelect.value = "";
          leaveSelect.disabled = true;
          if (leaveField) leaveField.classList.add("field-disabled");
          if (leaveLabel) leaveLabel.textContent = "Leave type (N/A)";
        }
      } else if (status === "leave") {
        if (inInput) {
          inInput.value = "";
          inInput.disabled = true;
          if (inField) inField.classList.add("field-disabled");
        }
        if (outInput) {
          outInput.value = "";
          outInput.disabled = true;
          if (outField) outField.classList.add("field-disabled");
        }
        if (leaveSelect) {
          leaveSelect.disabled = false;
          if (!leaveSelect.value) {
            for (var i = 0; i < leaveSelect.options.length; i++) {
              if (leaveSelect.options[i].value) {
                leaveSelect.selectedIndex = i;
                break;
              }
            }
          }
          if (leaveField) leaveField.classList.remove("field-disabled");
          if (leaveLabel) leaveLabel.textContent = "Leave type *";
        }
      } else if (status === "week_off" || status === "holiday") {
        if (inInput) {
          inInput.disabled = false;
          if (inField) inField.classList.remove("field-disabled");
        }
        if (outInput) {
          outInput.disabled = false;
          if (outField) outField.classList.remove("field-disabled");
        }
        if (leaveSelect) {
          leaveSelect.value = "";
          leaveSelect.disabled = true;
          if (leaveField) leaveField.classList.add("field-disabled");
          if (leaveLabel) leaveLabel.textContent = "Leave type (N/A)";
        }
      }
    }

    document.addEventListener("change", function (event) {
      var target = event.target;
      if (target && target.name === "status") {
        var form = target.closest("form.attendance-edit-form, form[action*='/attendance/mark']");
        if (form) syncForm(form, false);
      }
      // Manual entry: default times follow the shift of the employee picked.
      if (target && target.name === "employee_id" && target.tagName === "SELECT") {
        var entryForm = target.closest("form.attendance-edit-form");
        if (entryForm) {
          applyEmployeeShift(entryForm, target);
          var inField = $("input[name='check_in']", entryForm);
          var outField = $("input[name='check_out']", entryForm);
          if (inField) inField.value = "";
          if (outField) outField.value = "";
          syncForm(entryForm, false);
        }
      }
    });

    function applyEmployeeShift(form, select) {
      var option = select.options[select.selectedIndex];
      if (!option || !option.getAttribute("data-shift-start")) return;
      form.setAttribute("data-shift-start", option.getAttribute("data-shift-start"));
      form.setAttribute("data-shift-end", option.getAttribute("data-shift-end") || "");
    }

    $$("form.attendance-edit-form").forEach(function (form) {
      var employeeSelect = $("select[name='employee_id']", form);
      if (employeeSelect) applyEmployeeShift(form, employeeSelect);
      syncForm(form, true);
    });

    document.addEventListener("click", function (event) {
      var trigger = event.target.closest("[data-toggle-row]");
      if (!trigger) return;
      var targetId = trigger.getAttribute("data-toggle-row");
      var row = document.getElementById(targetId);
      if (row) {
        var form = $("form.attendance-edit-form, form[action*='/attendance/mark']", row);
        if (form) syncForm(form, true);
      }
    });
  }

  /* -------------------------------------------------- Zero Data Loss Autosave Engine */
  function initAutoDraftSaver() {
    var TARGET_FORMS = [
      '#leave-apply-form',
      '#loan-apply-dialog form',
      '#loan-modal form',
      '#request-correction form',
      'form.attendance-edit-form',
      'form[data-autosave]'
    ];
    var DRAFT_PREFIX = 'hrms_draft_';
    var SETTLE_MS = 10 * 60 * 1000;
    settleSubmittedDrafts();
    var forms = $$(TARGET_FORMS.join(', '));
    if (!forms.length) return;

    /* A draft is kept when its form is sent and settled on the page that answers:
       a success message deletes it, an error keeps it to be restored (ui-ux.md 7.2). */
    function settleSubmittedDrafts() {
      var outcome = $('.form-errors, .alert-err') ? 'error' : ($('.alert-ok') ? 'ok' : '');
      try {
        for (var i = localStorage.length - 1; i >= 0; i--) {
          var key = localStorage.key(i);
          if (!key || key.indexOf(DRAFT_PREFIX) !== 0) continue;
          var draft = JSON.parse(localStorage.getItem(key) || 'null');
          if (!draft || !draft.submitted) continue;
          var recent = Date.now() - draft.submitted < SETTLE_MS;
          if (!recent || outcome === 'ok') {
            localStorage.removeItem(key);
          } else if (outcome === 'error') {
            delete draft.submitted;
            draft.refused = true;
            localStorage.setItem(key, JSON.stringify(draft));
          }
        }
      } catch (e) {}
    }

    function getStorageKey(form) {
      var id = form.id || form.getAttribute('action') || 'form';
      return DRAFT_PREFIX + window.location.pathname.replace(/\/$/, '') + '_' + id;
    }

    function saveDraft(form, submitted) {
      var key = getStorageKey(form);
      var data = {};
      var elements = form.elements;
      var hasMeaningfulData = false;
      for (var i = 0; i < elements.length; i++) {
        var el = elements[i];
        if (!el.name || el.type === 'hidden' || el.type === 'password' || el.type === 'file' || el.name === '_csrf') continue;
        if (el.type === 'checkbox' || el.type === 'radio') {
          if (el.checked) {
            data[el.name] = el.value;
            hasMeaningfulData = true;
          }
        } else if (el.value && el.value.trim().length > 0) {
          data[el.name] = el.value;
          hasMeaningfulData = true;
        }
      }
      if (hasMeaningfulData) {
        var payload = { ts: Date.now(), fields: data };
        if (submitted) payload.submitted = Date.now();
        try {
          localStorage.setItem(key, JSON.stringify(payload));
        } catch (e) {}
      } else {
        try { localStorage.removeItem(key); } catch (e) {}
      }
    }

    function showToast(msg) {
      var toast = document.createElement('div');
      toast.className = 'ios-draft-toast';
      toast.innerHTML = '<span class="pulse-dot"></span><span></span><button type="button" aria-label="Dismiss">✕</button>';
      toast.querySelector('span:nth-child(2)').textContent = msg;
      document.body.appendChild(toast);
      window.setTimeout(function() { toast.classList.add('visible'); }, 50);
      var timer = window.setTimeout(function() {
        toast.classList.remove('visible');
        window.setTimeout(function() { toast.remove(); }, 300);
      }, 4000);
      toast.querySelector('button').addEventListener('click', function() {
        clearTimeout(timer);
        toast.classList.remove('visible');
        window.setTimeout(function() { toast.remove(); }, 200);
      });
    }

    function restoreDraft(form) {
      var key = getStorageKey(form);
      var raw;
      try { raw = localStorage.getItem(key); } catch (e) { return; }
      if (!raw) return;
      try {
        var payload = JSON.parse(raw);
        if (!payload || !payload.fields) return;
        if (payload.submitted) return;  // sent moments ago and not refused: nothing to restore
        // Expire drafts older than 7 days
        if (Date.now() - (payload.ts || 0) > 7 * 86400 * 1000) {
          localStorage.removeItem(key);
          return;
        }
        var fields = payload.fields;
        var restoredCount = 0;
        for (var name in fields) {
          if (!fields.hasOwnProperty(name)) continue;
          var val = fields[name];
          var el = form.elements[name];
          if (!el) continue;
          if (el.type === 'checkbox') {
            if (!el.checked && (val === '1' || val === el.value || val === true)) {
              el.checked = true;
              restoredCount++;
            }
          } else if (el.type === 'radio') {
            var radios = form.querySelectorAll('input[type=radio][name="' + name + '"]');
            radios.forEach(function(r) {
              if (r.value === val) { r.checked = true; restoredCount++; }
            });
          } else {
            if (!el.value || el.value === el.defaultValue) {
              el.value = val;
              restoredCount++;
            }
          }
        }
        if (restoredCount > 0) {
          showToast(payload.refused ? 'What you typed has been kept' : 'Draft restored from your last visit');
        }
      } catch (e) {}
    }

    forms.forEach(function(form) {
      restoreDraft(form);
      var debounceTimer = null;
      function onInput() {
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(function() { saveDraft(form); }, 350);
      }
      form.addEventListener('input', onInput);
      form.addEventListener('change', onInput);
      form.addEventListener('submit', function() {
        if (debounceTimer) clearTimeout(debounceTimer);
        saveDraft(form, true);  // deleted once the next page confirms success
      });
    });
  }

  function initCommandPalette() {
    var dialog = $("#cmdPaletteDialog");
    var input = $("#cmdPaletteInput");
    var list = $("#cmdPaletteList");
    var btn = $("#cmdPaletteBtn");
    var closeBtn = $("#cmdPaletteClose");
    if (!dialog || !input || !list) return;

    var navItems = [];
    var navRoot = $("aside.sidebar nav.nav") || $("aside.drawer nav.nav");
    if (navRoot) {
      var section = "Pages";
      Array.prototype.slice.call(navRoot.children).forEach(function (el) {
        if (el.classList.contains("nav-section")) {
          section = el.textContent.trim();
        } else if (el.tagName === "A") {
          var labelEl = el.querySelector("span");
          navItems.push({
            kind: "page",
            section: section,
            title: labelEl ? labelEl.textContent.trim() : el.textContent.trim(),
            href: el.getAttribute("href"),
          });
        }
      });
    }

    var activeIdx = 0;
    var currentResults = [];
    var searchTimer = null;
    var abortCtrl = null;

    function render(employees) {
      var q = input.value.trim().toLowerCase();
      var matchedPages = navItems.filter(function (item) {
        if (!q) return true;
        return item.title.toLowerCase().indexOf(q) !== -1 || item.section.toLowerCase().indexOf(q) !== -1;
      }).slice(0, q ? 8 : 12);

      currentResults = [];
      var html = "";
      if (employees && employees.length) {
        html += '<div class="cmd-group">Employees</div>';
        employees.forEach(function (emp) {
          var idx = currentResults.length;
          currentResults.push(emp.url);
          var sub = [emp.code, emp.department, emp.designation].filter(Boolean).join(" · ");
          html += '<a class="cmd-item" data-cmd-idx="' + idx + '" href="' + window.escapeHtml(emp.url) + '">' +
            '<span>' + window.escapeHtml(emp.name) + '</span>' +
            '<span class="cmd-item-sub">' + window.escapeHtml(sub) + '</span>' +
          '</a>';
        });
      }
      if (matchedPages.length) {
        html += '<div class="cmd-group">' + (q ? 'Matching pages' : 'Quick navigation') + '</div>';
        matchedPages.forEach(function (page) {
          var idx = currentResults.length;
          currentResults.push(page.href);
          html += '<a class="cmd-item" data-cmd-idx="' + idx + '" href="' + window.escapeHtml(page.href) + '">' +
            '<span>' + window.escapeHtml(page.title) + '</span>' +
            '<span class="cmd-item-sub">' + window.escapeHtml(page.section) + '</span>' +
          '</a>';
        });
      }
      if (!currentResults.length) {
        html = '<div class="cmd-empty">No matching pages or employees found.</div>';
      }
      list.innerHTML = html;
      activeIdx = 0;
      highlight();
    }

    function highlight() {
      var items = $$(".cmd-item", list);
      items.forEach(function (el, i) {
        el.classList.toggle("is-active", i === activeIdx);
      });
      if (items[activeIdx]) {
        items[activeIdx].scrollIntoView({ block: "nearest" });
      }
    }

    function openPalette() {
      input.value = "";
      render([]);
      if (typeof dialog.showModal === "function") {
        if (!dialog.open) dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
      input.focus();
    }

    function closePalette() {
      if (typeof dialog.close === "function" && dialog.open) dialog.close();
      else dialog.removeAttribute("open");
    }

    if (btn) btn.addEventListener("click", openPalette);
    if (closeBtn) closeBtn.addEventListener("click", closePalette);
    dialog.addEventListener("click", function (event) {
      if (event.target === dialog) closePalette();
    });

    input.addEventListener("input", function () {
      var q = input.value.trim();
      render([]);
      if (searchTimer) clearTimeout(searchTimer);
      if (abortCtrl) abortCtrl.abort();
      if (q.length < 2) return;
      searchTimer = setTimeout(function () {
        abortCtrl = typeof AbortController !== "undefined" ? new AbortController() : null;
        fetch("/api/quick-search?q=" + encodeURIComponent(q), {
          credentials: "same-origin",
          signal: abortCtrl ? abortCtrl.signal : undefined,
        })
          .then(function (r) { return r.ok ? r.json() : { employees: [] }; })
          .then(function (data) { render((data && data.employees) || []); })
          .catch(function () {});
      }, 140);
    });

    input.addEventListener("keydown", function (event) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (currentResults.length) {
          activeIdx = (activeIdx + 1) % currentResults.length;
          highlight();
        }
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        if (currentResults.length) {
          activeIdx = (activeIdx - 1 + currentResults.length) % currentResults.length;
          highlight();
        }
      } else if (event.key === "Enter") {
        if (currentResults[activeIdx]) {
          event.preventDefault();
          window.location.href = currentResults[activeIdx];
        }
      }
    });

    document.addEventListener("keydown", function (event) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (dialog.open) closePalette(); else openPalette();
      } else if (event.key === "/" && !dialog.open) {
        var tag = (document.activeElement && document.activeElement.tagName) || "";
        var editable = document.activeElement && document.activeElement.isContentEditable;
        if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT" && !editable) {
          event.preventDefault();
          openPalette();
        }
      }
    });
  }

  function initSalaryPrivacyToggle() {
    document.addEventListener("click", function (event) {
      var btn = event.target.closest("[data-salary-toggle]");
      if (!btn) return;
      var scope = btn.closest("[data-salary-scope]") || document;
      var revealed = btn.getAttribute("aria-pressed") === "true";
      var next = !revealed;
      btn.setAttribute("aria-pressed", next ? "true" : "false");
      btn.setAttribute("aria-label", next ? "Hide salary" : "Show salary");
      var eyeOpen = $(".eye-open", btn);
      var eyeClosed = $(".eye-closed", btn);
      if (eyeOpen) eyeOpen.style.display = next ? "none" : "";
      if (eyeClosed) eyeClosed.style.display = next ? "" : "none";
      var label = $(".salary-toggle-label", btn);
      if (label) label.textContent = next ? "Hide Salary" : "Show Salary";
      $$("[data-salary-mask]", scope).forEach(function (el) {
        el.textContent = next ? (el.getAttribute("data-real") || "—") : "₹••••••";
      });
    });
  }

  /* ------------------------------------------------------------ stay in place
     Forms carry <input name="return_to" data-return-here> (see return_field()).
     On submit it is set to the live address: the tab switched, the filters changed,
     plus the row the action was on, so the server sends the person straight back.
     <form data-row-leaves> (approve/reject in a queue): the row disappears, so the
     anchor is the next row instead.  <form data-anchor="id"> picks one explicitly. */
  function rowAnchor(form) {
    if (form.dataset.anchor) return form.dataset.anchor;
    // data-row-of: a form that lives outside its row (an expanded detail row, a drawer).
    var row = form.dataset.rowOf ? document.getElementById(form.dataset.rowOf)
                                 : form.closest("tr[id], [data-anchor-row][id]");
    if (!row) {
      var section = form.closest("[data-anchor-section][id]");
      return section ? section.id : "";
    }
    if (!form.hasAttribute("data-row-leaves")) return row.id;
    // The row is about to leave this list (approved, rejected): land on its neighbour.
    // Expanded detail rows and hidden rows are not landing places.
    function landable(el) {
      return el.id && !el.classList.contains("detail-row") && !el.classList.contains("hidden") && !el.hidden;
    }
    var near = row.nextElementSibling;
    while (near && !landable(near)) near = near.nextElementSibling;
    if (!near) {
      near = row.previousElementSibling;
      while (near && !landable(near)) near = near.previousElementSibling;
    }
    if (near) return near.id;
    var section = row.closest("[data-anchor-section][id]");
    return section ? section.id : "";
  }

  function initReturnTo() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.querySelectorAll) return;
      var fields = $$("input[data-return-here]", form);
      if (!fields.length) return;
      var url = new URL(window.location.href);
      url.searchParams.delete("ok");
      url.searchParams.delete("err");
      var anchor = rowAnchor(form);
      var target = url.pathname + url.search + (anchor ? "#" + anchor : "");
      fields.forEach(function (field) { field.value = target; });
    }, true);
  }

  /* A row or panel reached by #anchor after an action: open the panel it sits in. */
  function initTargetRow() {
    if (!window.location.hash || window.location.hash.length < 2) return;
    var el = null;
    try { el = document.getElementById(decodeURIComponent(window.location.hash.slice(1))); } catch (e) { return; }
    if (!el) return;
    var details = el.closest("details");
    if (details) details.open = true;
    // A row whose actions live in a "Manage" disclosure (Settings logins) reopens it,
    // so the next action is one click away.
    var inner = el.querySelector("details[data-open-on-target]");
    if (inner) inner.open = true;
  }

  /* Behaviour wired by data attributes instead of inline on*="" handlers
     (ui-ux.md Phase 3), so the markup carries no script:
       data-open-dialog="id" / data-close-dialog["=id"]   open or close a <dialog>
       data-autosubmit                                    submit the form when the control changes
       data-reload                                        reload the page
       data-click="id"                                    click another element
       data-toggle-hidden="id"                            a checkbox hides that element while ticked
       data-busy-text="…"                                 a form's submit button says this while it works
       data-onclick|data-onchange|data-oninput|data-onsubmit="fnName" [data-args='[…]'] [data-stop]
         calls the page function window[fnName] with `this` set to the element. In data-args,
         "$this", "$value" and "$event" stand for the element, its value and the event.
         Returning false cancels the default action, as an inline handler did. */
  /* --------------------------------------------------- focus (ui-ux.md 10)
     Native <dialog>: the browser traps focus; on close, focus goes back to whatever
     opened it. Older overlays (.modal-overlay.open, a shown .overlay-backdrop, the
     Ask HR drawer): focus moves in when they open, Tab stays inside, and focus goes
     back to the opener when they close. */
  var FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  function visibleFocusables(root) {
    return $$(FOCUSABLE, root).filter(function (el) { return el.getClientRects().length && getComputedStyle(el).visibility !== "hidden"; });
  }

  function overlayOpen(el) {
    if (el.classList.contains("overlay-backdrop")) return getComputedStyle(el).display !== "none";
    return el.classList.contains("open");
  }

  function initFocusManager() {
    if (window.HTMLDialogElement && !HTMLDialogElement.prototype.__hrmsFocus) {
      var showModal = HTMLDialogElement.prototype.showModal;
      HTMLDialogElement.prototype.showModal = function () {
        this.__returnFocus = document.activeElement;
        return showModal.apply(this, arguments);
      };
      HTMLDialogElement.prototype.__hrmsFocus = true;
      document.addEventListener("close", function (event) {
        var d = event.target, back = d && d.__returnFocus;
        if (!back || !back.isConnected || document.querySelector("dialog[open]")) return;
        window.setTimeout(function () {
          // an in-place action may already have moved focus to its message: leave it there
          if (document.activeElement === document.body || document.activeElement === null) back.focus();
        }, 0);
      }, true);
    }

    var overlays = $$(".modal-overlay, .overlay-backdrop, .ask-hr-drawer");
    if (!overlays.length) return;
    var state = new Map();
    function sync(el) {
      var open = overlayOpen(el);
      var was = state.get(el) || { open: false };
      if (open && !was.open) {
        state.set(el, { open: true, back: document.activeElement });
        window.setTimeout(function () {
          if (el.contains(document.activeElement)) return;
          var first = visibleFocusables(el)[0];
          if (first) first.focus();
        }, 60);
      } else if (!open && was.open) {
        state.set(el, { open: false });
        if (was.back && was.back.isConnected && (!document.activeElement || document.activeElement === document.body || el.contains(document.activeElement))) {
          was.back.focus();
        }
      }
    }
    var watcher = new MutationObserver(function (records) {
      records.forEach(function (r) { if (overlays.indexOf(r.target) !== -1) sync(r.target); });
    });
    overlays.forEach(function (el) {
      state.set(el, { open: overlayOpen(el) });
      watcher.observe(el, { attributes: true, attributeFilter: ["class", "style"] });
    });
    document.addEventListener("keydown", function (event) {
      if (event.key !== "Tab" || document.querySelector("dialog[open]")) return;
      var open = overlays.filter(overlayOpen);
      var top = open[open.length - 1];
      if (!top) return;
      var items = visibleFocusables(top);
      if (!items.length) return;
      var first = items[0], last = items[items.length - 1];
      if (!top.contains(document.activeElement)) { event.preventDefault(); first.focus(); }
      else if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
  }

  function initDelegatedHandlers() {
    function callPage(el, event, name) {
      var fn = window[name];
      if (typeof fn !== "function") return;
      var args = [];
      try { args = JSON.parse(el.getAttribute("data-args") || "[]"); } catch (e) { args = []; }
      args = args.map(function (a) {
        return a === "$this" ? el : a === "$value" ? el.value : a === "$event" ? event : a;
      });
      if (el.hasAttribute("data-stop")) event.stopPropagation();
      if (fn.apply(el, args) === false) event.preventDefault();
    }

    document.addEventListener("click", function (event) {
      var el = event.target.closest && event.target.closest(
        "[data-open-dialog], [data-close-dialog], [data-reload], [data-click], [data-onclick]");
      if (!el) return;
      if (el.hasAttribute("data-onclick")) { callPage(el, event, el.getAttribute("data-onclick")); return; }
      if (el.hasAttribute("data-open-dialog")) {
        var opening = document.getElementById(el.getAttribute("data-open-dialog"));
        if (opening && opening.showModal && !opening.open) { event.preventDefault(); opening.showModal(); }
        return;
      }
      if (el.hasAttribute("data-close-dialog")) {
        var id = el.getAttribute("data-close-dialog");
        var closing = id ? document.getElementById(id) : el.closest("dialog");
        if (closing && closing.close) { event.preventDefault(); closing.close(); }
        return;
      }
      if (el.hasAttribute("data-reload")) { event.preventDefault(); window.location.reload(); return; }
      var target = document.getElementById(el.getAttribute("data-click"));
      if (target) { event.preventDefault(); target.click(); }
    });

    document.addEventListener("change", function (event) {
      var el = event.target;
      if (!el || !el.getAttribute) return;
      if (el.hasAttribute("data-onchange")) callPage(el, event, el.getAttribute("data-onchange"));
      if (el.hasAttribute("data-toggle-hidden")) {
        var box = document.getElementById(el.getAttribute("data-toggle-hidden"));
        if (box) box.hidden = !!el.checked;
      }
      if (el.hasAttribute("data-autosubmit") && el.form) {
        // filter forms already apply themselves on change (initAutoFilters)
        var form = el.form;
        var autoFilter = form.matches("form.filters, form[data-autofilter]") &&
          (form.getAttribute("method") || "get").toLowerCase() === "get";
        if (!autoFilter) form.submit();
      }
    });

    document.addEventListener("input", function (event) {
      var el = event.target;
      if (el && el.getAttribute && el.hasAttribute("data-oninput")) callPage(el, event, el.getAttribute("data-oninput"));
    });

    // Capture, so a form's own check runs before the confirm, busy and in-place handlers see the submit.
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.getAttribute) return;
      if (form.hasAttribute("data-onsubmit")) callPage(form, event, form.getAttribute("data-onsubmit"));
      if (!event.defaultPrevented && form.hasAttribute("data-busy-text")) {
        var button = form.querySelector("button[type=submit]");
        var text = form.getAttribute("data-busy-text");
        if (button) window.setTimeout(function () { button.disabled = true; button.textContent = text; }, 0);
      }
    }, true);
  }

  document.addEventListener("DOMContentLoaded", function () {
    initDelegatedHandlers();
    initFocusManager();
    initFormFeedback();
    initReturnTo();
    initTargetRow();
    initDrawer();
    initCommandPalette();
    initSalaryPrivacyToggle();
    initAlerts();
    initReasonPrompt();
    initConfirm();
    initRowToggles();
    initBulk();
    initAttendanceForms();
    initImageDownscale();
    initSubmitFeedback();
    initAutoDraftSaver();
    initUnsavedGuard();
    initAutoFilters();
    initOfflineNotice();
    initNavGroups();
    initLateRules();
    initPasswordHelpers();
  });

  window.FakhriHRMS = {
    initFaceEnrolment: initFaceEnrolment
  };
})();
