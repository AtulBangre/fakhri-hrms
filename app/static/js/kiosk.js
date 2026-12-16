/* ==========================================================================
   Gate scanner — deliberately minimal.

   On screen: the camera, a result flash or confirmation card, two controls
   (flip camera, sound) and sign-out. Nothing else.

   No counters and no "who scanned before you". The page itself never carries
   a name: with Settings → Gate confirmation card = full, the scan response
   brings the card of the person who just scanned and it disappears after 3.5 s;
   with "anonymous" only IN/OUT and the time are shown.

   Behaviour
     * tap mode (default): camera off until a tap, up to 3 tries, then off again
     * continuous mode: auto-scan loop (~1.4 s), in-flight guard, server-side debounce
     * green = marked, amber = look again, red = problem
     * optional beep, tap-the-camera to scan now, wake lock, tiny status dot
   ========================================================================== */
(function () {
  "use strict";

  var cfg = window.KIOSK_CONFIG || {};
  var $ = function (id) { return document.getElementById(id); };

  // Registered gate tablets prove themselves with a device token kept in this browser.
  var DEVICE_KEY = "hrms_kiosk_device";
  function deviceHeaders(extra) {
    var headers = extra || {};
    try {
      var token = window.localStorage.getItem(DEVICE_KEY);
      if (token) headers["X-Kiosk-Device"] = token;
    } catch (e) { /* private mode: no registry support */ }
    return headers;
  }
  window.kioskDeviceHeaders = deviceHeaders;

  var video = $("video");
  var cam = $("cam");
  var guide = $("guide");
  var flash = $("flash");
  var flashIco = $("flashIco");
  var flashTxt = $("flashTxt");
  var flashTime = $("flashTime");
  var startBtn = $("startBtn");
  var flipBtn = $("flipBtn");
  var soundBtn = $("soundBtn");
  var soundIco = $("soundIco");
  var soundLbl = $("soundLbl");
  var liveDot = $("liveDot");
  var clock = $("clock");
  var stateDot = $("stateDot");
  var hud = $("hud");
  var hudTxt = $("hudTxt");
  var card = $("card");
  var cardPunch = $("cardPunch");
  var cardAvatar = $("cardAvatar");
  var cardName = $("cardName");
  var cardMeta = $("cardMeta");
  var cardWhen = $("cardWhen");
  var cardLate = $("cardLate");
  var cardCelebration = $("cardCelebration");
  var fireworksCanvas = $("fireworksCanvas");
  var fireworksRaf = null;

  function isRushHour() {
    if (!cfg.shiftStart && !cfg.shiftEnd) return false;
    var now = new Date();
    var curMinutes = now.getHours() * 60 + now.getMinutes();

    function parseMin(t) {
      if (!t) return null;
      var p = t.split(":");
      if (p.length < 2) return null;
      return parseInt(p[0], 10) * 60 + parseInt(p[1], 10);
    }

    var startMin = parseMin(cfg.shiftStart);
    var endMin = parseMin(cfg.shiftEnd);

    // Morning Rush: from shift_start to +20 min (e.g. 09:30 to 09:50)
    if (startMin !== null && curMinutes >= startMin && curMinutes <= (startMin + 20)) {
      return true;
    }
    // Evening Rush: from shift_end to +30 min (e.g. 18:30 to 19:00)
    if (endMin !== null && curMinutes >= endMin && curMinutes <= (endMin + 30)) {
      return true;
    }
    return false;
  }

  function computeTapMode() {
    if (cfg.activeChallenge) return true;
    if (isRushHour()) return false; // continuous auto-scan in rush hour
    return cfg.scanMode !== "continuous";
  }

  // Evaluated dynamically: during rush hours auto-scan is continuous, else respects tap settings.
  var tapMode = computeTapMode();
  var session = false;   // a tap-mode scan is in progress
  var cardTimer = null;
  var startLabel = startBtn.querySelector("strong").textContent;
  var startHint = startBtn.querySelector("small").textContent;

  var canvas = document.createElement("canvas");
  var stream = null;
  var facing = "user";
  var soundOn = true;
  var busy = false;
  var running = false;
  var pausedUntil = 0;
  var loopTimer = null;
  var pollTimer = null;
  var clockTimer = null;
  var wakeLock = null;
  var flashTimer = null;

  var SCAN_INTERVAL_MS = 1200;  // balanced continuous scan without overloading 1-OCPU FaceAPI
  var HOLD_SUCCESS_MS = 1600;   // was 2600
  var HOLD_NOTICE_MS = 1400;    // was 1700
  var HOLD_ERROR_MS = 1800;     // was 2200
  var HOLD_CARD_MS = 1800;      // was 3500: queue clears quickly
  var TAP_WARMUP_MS = 250;      // was 700: rapid shutter response
  var TAP_RETRY_MS = 600;       // was 900
  var TAP_ATTEMPTS = 3;
  var CHALLENGE_FRAMES = 5;
  var CHALLENGE_FRAME_GAP_MS = 400;
  var CHALLENGE_PROMPTS = {
    turn_left: "Slowly turn your head to your LEFT",
    turn_right: "Slowly turn your head to your RIGHT"
  };

  /* ------------------------------------------------------------------ audio */
  var audioCtx = null;
  function beep(kind) {
    if (!soundOn) return;
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      var osc = audioCtx.createOscillator();
      var gain = audioCtx.createGain();
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.type = "sine";
      var t = audioCtx.currentTime;
      if (kind === "ok") {
        osc.frequency.setValueAtTime(880, t);
        osc.frequency.setValueAtTime(1320, t + 0.09);
        gain.gain.setValueAtTime(0.15, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.26);
        osc.start(t); osc.stop(t + 0.27);
      } else if (kind === "warn") {
        osc.frequency.setValueAtTime(560, t);
        gain.gain.setValueAtTime(0.1, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.2);
        osc.start(t); osc.stop(t + 0.21);
      } else {
        osc.frequency.setValueAtTime(300, t);
        gain.gain.setValueAtTime(0.13, t);
        gain.gain.exponentialRampToValueAtTime(0.001, t + 0.32);
        osc.start(t); osc.stop(t + 0.33);
      }
    } catch (error) { /* sound is a nicety */ }
  }

  function speak(text) {
    if (!soundOn || !text) return;
    try {
      if (!("speechSynthesis" in window)) return;
      window.speechSynthesis.cancel();
      var utter = new SpeechSynthesisUtterance(String(text));
      utter.lang = "en-IN";
      utter.rate = 1.0;
      window.speechSynthesis.speak(utter);
    } catch (error) { /* speech is optional */ }
  }

  /* ---------------------------------------------------------------- feedback */
  function nowClock() {
    return new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function setGuide(state) {
    guide.className = "kiosk-guide" + (state ? " " + state : "");
    cam.className = "kiosk-cam" + (state ? " " + state : "");
  }

  /** kind: ok | warn | bad | "" (idle) */
  function show(kind, text, time, holdMs) {
    window.clearTimeout(flashTimer);
    flashIco.textContent = kind === "ok" ? "✓" : (kind === "warn" ? "!" : (kind === "bad" ? "✕" : "•"));
    flashTxt.textContent = text;
    flashTime.textContent = time || "";
    flash.hidden = false;
    flash.className = "kiosk-flash" + (kind ? " " + kind : "");
    setGuide(kind === "ok" ? "ok" : (kind === "warn" ? "warn" : (kind === "bad" ? "bad" : "")));
    if (holdMs) {
      flashTimer = window.setTimeout(function () {
        flash.hidden = true;
        setGuide("");
      }, holdMs);
    }
  }

  function clearFlash() {
    window.clearTimeout(flashTimer);
    flash.hidden = true;
    setGuide("");
  }

  /** Full-screen confirmation card; returns false when the response has none. */
  function showCard(info) {
    if (!info) return false;
    window.clearTimeout(cardTimer);
    clearFlash();
    card.className = "kiosk-card" + (info.punch === "OUT" ? " out" : "");
    cardPunch.textContent = info.punch === "OUT" ? "CHECKED OUT" : "CHECKED IN";
    if (info.avatar_url) {
      var img = document.createElement("img");
      img.src = info.avatar_url;
      img.alt = info.name || "";
      img.style.cssText = "width:100%;height:100%;border-radius:50%;object-fit:cover;";
      img.onerror = function () {
        cardAvatar.textContent = info.initials || "?";
      };
      cardAvatar.textContent = "";
      cardAvatar.appendChild(img);
    } else {
      cardAvatar.textContent = info.initials || "?";
    }
    cardName.textContent = info.name || "";
    cardMeta.textContent = [info.code, info.designation, info.department].filter(Boolean).join(" · ");
    cardWhen.textContent = info.time + " · " + info.date;
    if (info.late) {
      cardLate.textContent = info.late;
      cardLate.classList.remove("is-ontime");
      cardLate.hidden = false;
    } else if (info.punch === "IN") {
      cardLate.textContent = "On Time";
      cardLate.classList.add("is-ontime");
      cardLate.hidden = false;
    } else {
      cardLate.textContent = "";
      cardLate.hidden = true;
    }
    card.hidden = false;
    if (cardCelebration) {
      if (info.celebration && info.celebration.title) {
        cardCelebration.innerHTML = "";
        var st = document.createElement("strong");
        st.textContent = (info.celebration.icon ? info.celebration.icon + " " : "") + info.celebration.title;
        var sp = document.createElement("span");
        sp.textContent = info.celebration.message || "";
        cardCelebration.appendChild(st);
        cardCelebration.appendChild(sp);
        cardCelebration.hidden = false;
        launchFireworks();
      } else {
        cardCelebration.hidden = true;
        stopFireworks();
      }
    }
    cardTimer = window.setTimeout(hideCard, info.celebration ? HOLD_CARD_MS + 1500 : HOLD_CARD_MS);
    return true;
  }

  function stopFireworks() {
    if (fireworksRaf) {
      window.cancelAnimationFrame(fireworksRaf);
      fireworksRaf = null;
    }
    if (fireworksCanvas) {
      fireworksCanvas.hidden = true;
      var ctx = fireworksCanvas.getContext("2d");
      if (ctx) ctx.clearRect(0, 0, fireworksCanvas.width, fireworksCanvas.height);
    }
  }

  function launchFireworks() {
    if (!fireworksCanvas) return;
    stopFireworks();
    var rect = card.getBoundingClientRect();
    var w = fireworksCanvas.width = Math.max(320, rect.width || window.innerWidth);
    var h = fireworksCanvas.height = Math.max(480, rect.height || window.innerHeight);
    fireworksCanvas.hidden = false;
    var ctx = fireworksCanvas.getContext("2d");
    var colors = ["#f59e0b", "#ef4444", "#10b981", "#3b82f6", "#ec4899", "#eab308", "#a855f7"];
    var particles = [];

    function burst(cx, cy, count) {
      for (var i = 0; i < count; i++) {
        var angle = (Math.PI * 2 * i) / count + (Math.random() - 0.5) * 0.25;
        var speed = 2.2 + Math.random() * 5.2;
        particles.push({
          x: cx, y: cy,
          vx: Math.cos(angle) * speed,
          vy: Math.sin(angle) * speed - 1.2,
          size: 3 + Math.random() * 3.5,
          color: colors[i % colors.length],
          alpha: 1,
          decay: 0.012 + Math.random() * 0.012,
        });
      }
    }

    burst(w * 0.25, h * 0.24, 34);
    burst(w * 0.75, h * 0.22, 34);
    window.setTimeout(function () { if (!card.hidden) burst(w * 0.5, h * 0.18, 42); }, 450);
    window.setTimeout(function () { if (!card.hidden) burst(w * 0.3, h * 0.32, 28); }, 950);

    function frame() {
      ctx.clearRect(0, 0, w, h);
      var alive = false;
      for (var i = 0; i < particles.length; i++) {
        var p = particles[i];
        if (p.alpha <= 0) continue;
        alive = true;
        p.x += p.vx;
        p.y += p.vy;
        p.vy += 0.11;
        p.vx *= 0.985;
        p.alpha -= p.decay;
        ctx.globalAlpha = Math.max(0, p.alpha);
        ctx.fillStyle = p.color;
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.size, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
      if (alive && !card.hidden) {
        fireworksRaf = window.requestAnimationFrame(frame);
      } else {
        stopFireworks();
      }
    }
    fireworksRaf = window.requestAnimationFrame(frame);
  }

  function hideCard() {
    window.clearTimeout(cardTimer);
    stopFireworks();
    card.hidden = true;
  }

  /* ---------------------------------------------------------------- capture */
  /** Draw the current video frame. Always raw: CSS mirrors only the preview. */
  function grabFrame(onBlob) {
    var w = video.videoWidth, h = video.videoHeight;
    if (!stream || !w || !h) return onBlob(null);
    // ~480 px on the long edge is optimal for fast YuNet detection and tiny payload (<20KB).
    var scale = Math.min(1, 480 / Math.max(w, h));
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    canvas.toBlob(onBlob, "image/jpeg", 0.75);
  }

  var offline = window.KioskOffline || { available: false };

  function isUnreachable(body) {
    return !!body && (body.action === "connection" || body.action === "service_down");
  }

  /** Keep the frame on this device. The server identifies the person when it syncs. */
  function saveOffline(blob, done) {
    offline.save(blob).then(function () {
      busy = false;
      refreshQueue();
      done({ action: "saved_offline" });
    }).catch(function (error) {
      busy = false;
      done({ action: error && error.message === "full" ? "offline_full" : "offline_failed" });
    });
  }

  function postScan(data, done, fallbackFrame) {
    data.append("_csrf", cfg.csrf);
    fetch(cfg.markUrl, { method: "POST", body: data, credentials: "same-origin", headers: deviceHeaders() })
      .then(function (response) {
        return response.json().then(function (body) { return { ok: response.ok, body: body }; });
      })
      .then(function (out) { return out.body; })
      .catch(function () { return { action: "connection" }; })
      .then(function (body) {
        if (isUnreachable(body) && offline.available && fallbackFrame) return saveOffline(fallbackFrame, done);
        busy = false;
        done(body);
      });
  }

  /**
   * Send one frame, or a head-turn sequence. ``done(body)`` runs once with the response (or null).
   * ``byTap``: someone asked for this scan. With no network the server cannot say whether a
   * frame holds a face, so the automatic loop must not save a photo every tick.
   */
  function capture(done, byTap) {
    done = done || function () {};
    if (!stream || busy || !running || Date.now() < pausedUntil) return done(null);
    if (!video.videoWidth || !video.videoHeight) return done(null);
    var noNetwork = offline.available && navigator.onLine === false;
    if (noNetwork && !byTap) return done(null);

    busy = true;
    if (noNetwork) {
      return grabFrame(function (blob) {
        if (!blob) { busy = false; return done(null); }
        saveOffline(blob, done);
      });
    }
    if (cfg.activeChallenge) return challengeScan(done);
    grabFrame(function (blob) {
      if (!blob) { busy = false; return done(null); }
      var data = new FormData();
      data.append("image", blob, "scan.jpg");
      postScan(data, done, blob);
    });
  }

  function challengeScan(done) {
    var request = new FormData();
    request.append("_csrf", cfg.csrf);
    fetch(cfg.challengeUrl, { method: "POST", body: request, credentials: "same-origin", headers: deviceHeaders() })
      .then(function (response) { return response.json(); })
      .catch(function () { return { action: "connection" }; })
      .then(function (challenge) {
        if (!challenge || !challenge.challenge_token) {
          var reply = challenge && challenge.action ? challenge : { action: "service_down" };
          // A head-turn needs the server, so an offline scan is the single frame.
          if (isUnreachable(reply) && offline.available) {
            return grabFrame(function (blob) {
              if (!blob) { busy = false; return done(reply); }
              saveOffline(blob, done);
            });
          }
          busy = false;
          return done(reply);
        }
        collectFrames(challenge, done);
      });
  }

  /** The first frame is taken before the prompt, so it shows the person facing the camera. */
  function collectFrames(challenge, done) {
    var data = new FormData();
    data.append("challenge_token", challenge.challenge_token);
    var taken = 0;
    var firstFrame = null;

    function next() {
      grabFrame(function (blob) {
        if (!blob) { busy = false; hud.hidden = true; return done(null); }
        firstFrame = firstFrame || blob;
        data.append("frames", blob, taken + ".jpg");
        taken += 1;
        if (taken === 1) {
          hudTxt.textContent = CHALLENGE_PROMPTS[challenge.action] || "Follow the prompt";
          hud.hidden = false;
        }
        if (taken < CHALLENGE_FRAMES) {
          window.setTimeout(next, CHALLENGE_FRAME_GAP_MS);
          return;
        }
        hudTxt.textContent = "Verifying identity…";
        postScan(data, done, firstFrame);
      });
    }
    next();
  }

  function handle(body) {
    if (!body || typeof body !== "object") {
      show("bad", "Unexpected response", "", HOLD_ERROR_MS);
      return;
    }
    var name = cfg.showName && body.employee ? (body.employee.name || "") : "";

    switch (body.action) {
      case "saved_offline":
        show("ok", "Saved", "offline · marks when back online", HOLD_SUCCESS_MS);
        beep("ok");
        pausedUntil = Date.now() + HOLD_SUCCESS_MS;
        setState("bad");
        return;
      case "offline_full":
        show("bad", "Offline storage is full", "ask HR to mark you", HOLD_ERROR_MS);
        beep("bad");
        pausedUntil = Date.now() + HOLD_ERROR_MS;
        return;
      case "offline_failed":
        show("bad", "Could not save the scan", "please try again", HOLD_ERROR_MS);
        beep("bad");
        pausedUntil = Date.now() + HOLD_ERROR_MS;
        return;
      case "check_in":
      case "check_out": {
        var first = (name || "").trim().split(/\s+/)[0];
        var celebVoice = (body.card && body.card.celebration && body.card.celebration.voice_text) ? (" " + body.card.celebration.voice_text) : "";
        var voiceMsg = body.action === "check_out"
          ? (first ? "Goodbye " + first + ", checked out" : "Checked out")
          : ((first ? "Welcome " + first + ", checked in." : "Checked in.") + celebVoice);
        if (showCard(body.card)) {
          beep("ok");
          speak(voiceMsg);
          pausedUntil = Date.now() + HOLD_CARD_MS;
          break;
        }
        if (body.action === "check_out") {
          show("ok", "OUT" + (name ? " · " + name : ""), (body.check_out || nowClock()).slice(0, 5), HOLD_SUCCESS_MS);
          beep("ok");
          speak(voiceMsg);
          pausedUntil = Date.now() + HOLD_SUCCESS_MS;
          break;
        }
        show("ok", "IN" + (name ? " · " + name : ""), (body.check_in || nowClock()).slice(0, 5), HOLD_SUCCESS_MS);
        beep("ok");
        speak(voiceMsg);
        pausedUntil = Date.now() + HOLD_SUCCESS_MS;
        break;
      }
      case "duplicate":
        show("warn", "Already scanned", "wait a moment", HOLD_NOTICE_MS);
        beep("warn");
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
        break;
      case "too_early":
        show("warn", "Too early to check out", "try after " + (body.checkout_after || ""), HOLD_NOTICE_MS);
        beep("warn");
        speak("Too early to check out");
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
        break;
      case "already_done":
        show("warn", "Already done today", (body.check_out || "").slice(0, 5), HOLD_NOTICE_MS);
        beep("warn");
        speak("Already marked today");
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
        break;
      case "blocked":
        show("warn", "On leave today", "", HOLD_NOTICE_MS);
        beep("warn");
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
        break;
      case "inactive":
        show("warn", "Not active", "ask HR", HOLD_NOTICE_MS);
        beep("warn");
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
        break;
      case "no_face":
        show("warn", "No face found", "step into the oval", HOLD_NOTICE_MS);
        pausedUntil = Date.now() + 1200;
        break;
      case "unknown_face":
        show("bad", "Not recognised", "ask HR to enrol", HOLD_ERROR_MS);
        beep("bad");
        pausedUntil = Date.now() + HOLD_ERROR_MS;
        break;
      case "spoof_detected":
        show("bad", "Liveness check failed", "face the camera yourself or ask HR", HOLD_ERROR_MS + 1000);
        beep("bad");
        pausedUntil = Date.now() + HOLD_ERROR_MS + 1000;
        break;
      case "retry":
        show("warn", body.message || "Please try again", "", HOLD_NOTICE_MS);
        pausedUntil = Date.now() + 1200;
        break;
      case "connection":
        show("bad", "Connection problem", "server did not answer", HOLD_ERROR_MS);
        setState("bad");
        pausedUntil = Date.now() + HOLD_ERROR_MS;
        return;
      case "service_down":
      case "service_error":
        show("bad", "Scanner offline", "use the HR console", HOLD_ERROR_MS);
        beep("bad");
        setState("bad");
        pausedUntil = Date.now() + 4000;
        break;
      default:
        show(body.kind === "error" ? "bad" : "warn", body.message || body.action || "Notice", "", HOLD_NOTICE_MS);
        pausedUntil = Date.now() + HOLD_NOTICE_MS;
    }

    setState(body.action === "service_down" || body.action === "service_error" ? "bad" : "ok");
  }

  /** Holding time of whatever ``handle`` just put on screen. */
  function holdFor(body) {
    if (!body) return HOLD_NOTICE_MS;
    if (body.card) return HOLD_CARD_MS;
    if (body.action === "check_in" || body.action === "check_out" || body.action === "saved_offline") return HOLD_SUCCESS_MS;
    return body.kind === "error" || body.action === "connection" ? HOLD_ERROR_MS : HOLD_NOTICE_MS;
  }

  /* --------------------------------------------------------------- tap mode */
  function tapScan() {
    if (session) return;
    session = true;
    hideCard();
    clearFlash();
    startBtn.hidden = true;
    hudTxt.textContent = "Verifying identity…";
    hud.hidden = false;
    startCamera(function (started) {
      if (!started) { hud.hidden = true; session = false; return; }
      window.setTimeout(function () { attempt(1); }, TAP_WARMUP_MS);
    });

    function attempt(n) {
      pausedUntil = 0;
      capture(function (body) {
        var retry = !body || body.action === "no_face" || body.action === "retry";
        if (retry && n < TAP_ATTEMPTS) {
          hudTxt.textContent = (body && body.action === "retry" && body.message) || "Look straight at the camera…";
          window.setTimeout(function () { attempt(n + 1); }, TAP_RETRY_MS);
          return;
        }
        hud.hidden = true;
        stopCamera(true);                 // camera off as soon as we have an answer
        if (body) handle(body);
        else show("warn", "No face found", "tap and look into the oval", HOLD_NOTICE_MS);
        window.setTimeout(function () {
          session = false;
          startBtn.hidden = false;
        }, holdFor(body));
      }, true);
    }
  }

  /* ----------------------------------------------------------------- camera */
  function startCamera(onReady) {
    onReady = onReady || function () {};
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      show("bad", "No camera access", "use HTTPS", 4000);
      startBtn.hidden = false;
      startBtn.querySelector("strong").textContent = "Camera needs HTTPS";
      startBtn.querySelector("small").textContent = "open this page over https://";
      return onReady(false);
    }
    if (cfg.faceRequired && !cfg.faceHealthy && !offline.available) {
      show("bad", "Scanner disabled", "face service offline", 4000);
      startBtn.hidden = false;
      return onReady(false);
    }

    startBtn.querySelector("strong").textContent = "Starting…";
    startBtn.querySelector("small").textContent = "allow the camera when asked";

    function openStream(constraints) {
      return navigator.mediaDevices.getUserMedia(constraints);
    }

    openStream({
      video: {
        facingMode: { ideal: facing },
        width: { ideal: 1280 },
        height: { ideal: 720 }
      },
      audio: false
    }).catch(function (err) {
      var name = err && err.name;
      if (name === "NotFoundError" || name === "OverconstrainedError") {
        return openStream({ video: true, audio: false });
      }
      throw err;
    }).then(function (mediaStream) {
      if (stream) stream.getTracks().forEach(function (t) { t.stop(); });
      stream = mediaStream;
      video.srcObject = mediaStream;
      cam.classList.toggle("mirror", facing === "user");
      running = true;
      startBtn.hidden = true;
      startBtn.querySelector("strong").textContent = startLabel;
      startBtn.querySelector("small").textContent = startHint;
      liveDot.hidden = false;
      setState("ok");
      clearFlash();
      requestWakeLock();
      if (tapMode) return onReady(true);
      if (cfg.showName) show("", "Ready", "", 0);
      if (!loopTimer) {
        loopTimer = window.setInterval(function () {
          capture(function (body) { if (body) handle(body); });
        }, SCAN_INTERVAL_MS);
      }
      onReady(true);
    }).catch(function (error) {
      running = false;
      startBtn.hidden = false;
      startBtn.querySelector("strong").textContent = "Tap to retry";
      var errName = (error && error.name) || "";
      var title = "Camera error";
      var hint = "camera unavailable";
      if (errName === "NotAllowedError" || errName === "PermissionDeniedError") {
        title = "Camera blocked";
        hint = "allow camera permission in browser settings";
      } else if (errName === "NotFoundError" || errName === "DevicesNotFoundError") {
        title = "No camera found";
        hint = "no camera detected on this device";
      } else if (errName === "NotReadableError" || errName === "TrackStartError") {
        title = "Camera busy";
        hint = "close other apps using the camera";
      }
      startBtn.querySelector("small").textContent = hint;
      show("bad", title, errName, 3500);
      setState("bad");
      onReady(false);
    });
  }

  /** ``keepScreen``: leave the result on screen (tap mode turns the camera off under it). */
  function stopCamera(keepScreen) {
    if (stream) {
      stream.getTracks().forEach(function (t) { t.stop(); });
      stream = null;
    }
    video.srcObject = null;
    running = false;
    liveDot.hidden = true;
    if (!keepScreen) {
      startBtn.hidden = false;
      clearFlash();
    }
    releaseWakeLock();
  }

  function setState(state) {
    stateDot.dataset.state = state; // ok | bad | idle
  }

  /* --------------------------------------------------------------- wake lock */
  function requestWakeLock() {
    if (!("wakeLock" in navigator)) return;
    navigator.wakeLock.request("screen").then(function (lock) {
      wakeLock = lock;
      lock.addEventListener("release", function () { wakeLock = null; });
    }).catch(function () { /* not critical */ });
  }
  function releaseWakeLock() {
    if (wakeLock) { wakeLock.release().catch(function () {}); wakeLock = null; }
  }
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && stream) requestWakeLock();
  });

  /* --------------------------------------------------- saved offline scans */
  var queueBadge = $("offlineBadge");
  var needsSignIn = false;

  function refreshQueue() {
    if (!offline.available) return Promise.resolve(0);
    return offline.count().then(function (total) {
      queueBadge.hidden = !total;
      queueBadge.textContent = needsSignIn ? total + " saved · sign in to send" : total + " saved";
      return total;
    });
  }

  function syncSaved() {
    if (!offline.available) return;
    offline.sync().then(function (outcome) {
      needsSignIn = outcome.state === "auth";
      refreshQueue();
    });
  }

  /* ------------------------------------------------------------ status dot */
  function poll() {
    fetch(cfg.statusUrl, { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.server_time) clock.textContent = data.server_time;
        if (data.csrf) cfg.csrf = data.csrf;  // a cached scanner page may carry an older token
        if (offline.available) offline.serverStatus(data);
        var face = data.face_service || {};
        setState(face.ok ? (running ? "ok" : "idle") : "bad");
        stateDot.title = face.ok ? "Scanner ready" : ("Face service: " + (face.detail || "offline"));
        if (face.ok) syncSaved();
      })
      .catch(function () {
        setState("bad");
        stateDot.title = "Cannot reach the server";
      });
  }

  /* -------------------------------------------------------------- controls */
  document.addEventListener("DOMContentLoaded", function () {
    // One gesture starts the camera (required by iOS, and for the permission prompt).
    // Tap mode: every tap is one scan. Continuous: the tap starts the loop, later
    // taps scan immediately instead of waiting for the next tick.
    cam.addEventListener("click", function (event) {
      if (event.target.closest && event.target.closest("#card")) { hideCard(); return; }
      if (tapMode) { tapScan(); return; }
      if (!running) { startCamera(); return; }
      pausedUntil = 0;
      capture(function (body) { if (body) handle(body); }, true);
    });

    window.addEventListener("online", poll);
    window.addEventListener("offline", function () {
      setState("bad");
      stateDot.title = "No network: scans are saved on this device";
    });
    var quit = document.querySelector(".kiosk-quit");
    if (quit) {
      quit.addEventListener("submit", function (event) {
        if (!queueBadge.hidden && !window.confirm("Scans saved on this device have not been sent yet. They stay here and send after the next sign-in. Sign out?")) {
          event.preventDefault();
        }
      });
    }
    refreshQueue();

    flipBtn.addEventListener("click", function () {
      facing = facing === "user" ? "environment" : "user";
      cam.classList.toggle("mirror", facing === "user");
      flipBtn.classList.add("is-active");
      window.setTimeout(function () { flipBtn.classList.remove("is-active"); }, 350);
      if (running && !tapMode) startCamera();   // restart on the other camera
      var label = flipBtn.querySelector(".lbl");
      if (label) label.textContent = facing === "user" ? "Front" : "Back";
    });

    soundBtn.addEventListener("click", function () {
      soundOn = !soundOn;
      soundBtn.classList.toggle("is-on", soundOn);
      soundIco.textContent = soundOn ? "🔔" : "🔕";
      soundLbl.textContent = soundOn ? "Sound" : "Muted";
      if (!soundOn && "speechSynthesis" in window) {
        try { window.speechSynthesis.cancel(); } catch (e) {}
      }
      if (soundOn) beep("warn");
    });

    poll();
    pollTimer = window.setInterval(poll, 20000);
    clockTimer = window.setInterval(function () {
      clock.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      var newMode = computeTapMode();
      if (newMode !== tapMode) {
        tapMode = newMode;
        if (!tapMode) {
          // Switched to continuous auto-scan during rush hour
          if (!running) startCamera();
        } else {
          // Switched to battery-saving tap mode
          if (loopTimer) {
            window.clearInterval(loopTimer);
            loopTimer = null;
          }
          stopCamera();
        }
      }
    }, 1000);

    window.addEventListener("beforeunload", function () {
      stopCamera();
      if (loopTimer) window.clearInterval(loopTimer);
      if (pollTimer) window.clearInterval(pollTimer);
      if (clockTimer) window.clearInterval(clockTimer);
    });

    var registerBtn = $("registerDeviceBtn");
    if (registerBtn && cfg.canRegisterDevice) {
      registerBtn.hidden = false;
      try { if (window.localStorage.getItem(DEVICE_KEY)) registerBtn.textContent = "Tablet registered ✓"; } catch (e) {}
      registerBtn.addEventListener("click", function () {
        var name = window.prompt("Name this gate tablet (for example: Main gate)", "Main gate");
        if (!name) return;
        var data = new FormData();
        data.append("_csrf", cfg.csrf);
        data.append("device_name", name);
        fetch(cfg.devicesUrl, { method: "POST", body: data, credentials: "same-origin" })
          .then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
          .then(function (out) {
            if (!out.ok || !out.body.device_token) {
              window.alert((out.body && (out.body.detail || out.body.error)) || "Could not register this tablet.");
              return;
            }
            window.localStorage.setItem(DEVICE_KEY, out.body.device_token);
            registerBtn.textContent = "Tablet registered ✓";
            window.alert("This tablet is registered. Sign out and sign in with the kiosk login to start marking attendance. "
              + "If the tablet is lost, revoke it from Settings and it stops working at once.");
          })
          .catch(function () { window.alert("No connection. Please try again."); });
      });
    }

    // Continuous kiosks usually already granted the camera: start without a tap.
    // Tap mode keeps the camera off until someone taps.
    if (!tapMode && navigator.permissions && navigator.permissions.query) {
      navigator.permissions.query({ name: "camera" }).then(function (status) {
        if (status.state === "granted") startCamera();
      }).catch(function () { /* Safari: wait for the tap */ });
    }
  });
})();
