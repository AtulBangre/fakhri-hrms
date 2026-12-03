/* Native Capacitor bridge (active ONLY inside the Android/iOS APK/IPA).
 * Handles FCM/APNs registration, CSRF-safe API calls, notification tap routing,
 * Android hardware back button, logout token cleanup, and PDF/export downloads.
 */
(function () {
  "use strict";

  var cap = window.Capacitor;
  if (!cap || typeof cap.isNativePlatform !== "function" || !cap.isNativePlatform()) {
    return;
  }

  var plugins = cap.Plugins || {};
  var PushNotifications = plugins.PushNotifications;
  var CapApp = plugins.App;
  var Browser = plugins.Browser;
  var TOKEN_KEY = "hrms_native_push_token";

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  function postJson(url, body, keepalive) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      keepalive: !!keepalive,
      headers: {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken(),
      },
      body: JSON.stringify(body || {}),
    });
  }

  function initPush() {
    if (!PushNotifications) return;

    PushNotifications.addListener("registration", function (tokenObj) {
      var token = tokenObj && tokenObj.value;
      if (!token) return;
      try { localStorage.setItem(TOKEN_KEY, token); } catch (e) {}
      var platform = typeof cap.getPlatform === "function" ? cap.getPlatform() : "android";
      postJson("/api/mobile/register-device", {
        token: token,
        platform: platform === "ios" ? "ios" : "android",
        device_name: navigator.userAgent.slice(0, 100),
        voice_enabled: true,
      }).catch(function () {});
    });

    PushNotifications.addListener("pushNotificationActionPerformed", function (action) {
      var data = (action && action.notification && action.notification.data) || {};
      var target = data.url || "/";
      if (target && target.charAt(0) === "/") {
        window.location.href = target;
      }
    });

    PushNotifications.checkPermissions()
      .then(function (status) {
        if (status && status.receive === "granted") {
          return PushNotifications.register();
        }
        return PushNotifications.requestPermissions().then(function (req) {
          if (req && req.receive === "granted") {
            return PushNotifications.register();
          }
          return null;
        });
      })
      .catch(function () {});
  }

  function initBackButton() {
    if (!CapApp) return;
    CapApp.addListener("backButton", function (ev) {
      if (ev && ev.canGoBack && window.location.pathname !== "/me" && window.location.pathname !== "/dashboard") {
        window.history.back();
      } else if (typeof CapApp.exitApp === "function") {
        CapApp.exitApp();
      }
    });
  }

  function initLogoutCleanup() {
    document.addEventListener("submit", function (event) {
      var form = event.target;
      if (!form || !form.getAttribute || form.dataset.logoutCleaned === "1") return;
      if ((form.getAttribute("action") || "").indexOf("/logout") !== -1) {
        var tok = "";
        try { tok = localStorage.getItem(TOKEN_KEY) || ""; } catch (e) {}
        if (tok) {
          event.preventDefault();
          form.dataset.logoutCleaned = "1";
          postJson("/api/mobile/unregister-device", { token: tok }, true)
            .catch(function () {})
            .finally(function () {
              try { localStorage.removeItem(TOKEN_KEY); } catch (e) {}
              form.submit();
            });
        }
      }
    });
  }

  function initDownloadAndExternalLinks() {
    document.addEventListener("click", function (event) {
      var link = event.target.closest("a[href]");
      if (!link) return;
      var href = link.getAttribute("href") || "";
      var isFile = link.hasAttribute("download") || /\.(pdf|csv|xlsx)(\?|$)/i.test(href);
      var isExternal = /^https?:\/\//i.test(href) && href.indexOf(window.location.origin) !== 0;
      if ((isFile || isExternal) && Browser && typeof Browser.open === "function") {
        event.preventDefault();
        var fullUrl = href.charAt(0) === "/" ? window.location.origin + href : href;
        Browser.open({ url: fullUrl }).catch(function () {
          window.open(fullUrl, "_blank", "noopener");
        });
      }
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initPush();
    initBackButton();
    initLogoutCleanup();
    initDownloadAndExternalLinks();
  });
})();
