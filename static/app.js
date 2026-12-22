/* PiDog Console client.
 *
 * One WebSocket to the server (/ws). Every control is a single click that
 * sends one JSON command; the server answers with `state` (what the dog is
 * doing now + how the last command ended), `telemetry` (~5 Hz sensors) and
 * `log` lines. The page always shows, as plain text, whether the last click
 * reached the server and what came of it — so a GUI-reading agent can operate
 * it from screenshots alone.
 *
 * Safety pieces kept from the original console:
 *  - 0.5 s ping heartbeat (the server auto-stops the dog when pings stop)
 *  - reconnect with exponential backoff (0.5 s -> 8 s)
 *  - driver / viewer roles (only the driver tab can command)
 *  - hold-to-drive for people: hold W/A/S/D or press-and-hold a Move button;
 *    the page renews the hold 4x a second and the server stops the dog if
 *    renewals stop. Stops on release, window blur, tab hide and E-STOP.
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  let ACTIONS = [];             // sent by the server: {name, label, needs, does}
  const HEAD_STEP = 15, YAW_LIMIT = 80, PITCH_LIMIT = 30;
  const NO_REPLY_MS = 4000;
  const LOG_MAX = 200;
  const DRIVE_KEYS = { w: "forward", s: "backward", a: "left", d: "right" };
  const KEY_HOLD_MS = 180;
  const HOLD_MS = 350;          // a Move button held this long drives instead of stepping
  const COLOR_NAMES = { red: "Red", green: "Green", blue: "Blue", yellow: "Yellow",
    pink: "Pink", cyan: "Cyan", white: "White", black: "Off" };
  const STYLE_NAMES = { breath: "Breath", boom: "Boom", bark: "Bark", monochromatic: "Steady" };
  const TOUCH_NAMES = { none: "None", L: "Back", R: "Front", LS: "Back to front", RS: "Front to back" };

  // ---------------------------------------------------------------- state
  const S = {
    connected: false,
    role: null,                 // "driver" | "viewer" | null (unknown yet)
    engaged: false,
    speed: 98,
    secPerStep: 1.5,
    task: null,
    taskStartLocal: 0,          // Date.now() when the current task began (server-reported)
    taskEta: null,              // expected seconds, when the server knows
    progress: null,             // [step, of] from telemetry (of = null for turns)
    speech: null,
    last: { ok: null, text: "No command yet", at: null },
    maxSteps: 5,
    obstacleCm: 20,
    tel: {},
    telAt: 0,
  };
  let steps = 1;
  let lightStyle = "breath";
  let headTarget = { yaw: 0, pitch: 0 };
  let headLocalUntil = 0;       // while > now, don't overwrite headTarget from telemetry
  let sent = null;              // { label, at, noReply }
  let pending = null;           // { label, at } waiting for any server reaction
  let ws = null;
  let retryMs = 500;
  let reconnectAt = 0;

  // PiDog waits (1000 - 9.9*speed) ms per gait frame; one walk step = 49 frames
  const secPerStep = (speed) => Math.round(49 * Math.max(10, 1000 - 9.9 * speed) / 100) / 10;

  // --------------------------------------------------------------- helpers
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const cap = (s) => (s ? String(s).charAt(0).toUpperCase() + String(s).slice(1) : s);
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const signed = (v, digits = 0) => {
    if (!isNum(v)) return "—";
    const r = Number(v.toFixed(digits));
    return (r > 0 ? "+" : "") + r.toFixed(digits);
  };
  // -30 -> "30° left": the head and the body count left and right with opposite signs
  const sided = (v, plus, minus, zero = "0°") => {
    const r = Math.round(v);
    return r === 0 ? zero : `${Math.abs(r)}° ${r > 0 ? plus : minus}`;
  };
  const clock = (ms) => new Date(ms).toLocaleTimeString([], { hour12: false });
  const ago = (ms) => {
    const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
    if (s < 60) return `${s} s ago`;
    const m = Math.floor(s / 60);
    return m < 60 ? `${m} min ago` : `${Math.floor(m / 60)} h ago`;
  };
  function setText(el, text) {
    if (typeof el === "string") el = $(el);
    if (el && el.textContent !== text) el.textContent = text;
  }
  function setCls(el, cls, on) {
    if (typeof el === "string") el = $(el);
    if (el) el.classList.toggle(cls, !!on);
  }
  // compass-style word for an angle where 0 = straight ahead, clockwise
  function directionWord(deg) {
    const words = ["ahead", "front-right", "right", "back-right", "behind", "back-left", "left", "front-left"];
    return words[Math.round((((deg % 360) + 360) % 360) / 45) % 8];
  }

  // --------------------------------------------------------- noticed and log
  function feedRow(when, text, cls) {
    const li = document.createElement("li"); li.className = cls;
    const ts = document.createElement("span"); ts.textContent = when;
    const m = document.createElement("p"); m.textContent = text;
    li.append(ts, m);
    return li;
  }
  // everything sent from this page ("you") and every answer ("dog")
  function addLog(msg, level = "info", src = "you", tsMs = Date.now()) {
    const log = $("log");
    log.prepend(feedRow(clock(tsMs), `${src}: ${msg}`, `${level} ${src}`));
    while (log.children.length > LOG_MAX) log.lastChild.remove();
  }
  // what the dog felt, heard and saw (kept by the server)
  function renderSenses() {
    const list = S.senses || [];
    const rows = list.length ? [...list].reverse().map((e) => [clock(e.at * 1000), e.text])
      : [["", S.engaged ? "Nothing yet" : "Nothing yet. Touch, sound and bumps are felt only while engaged"]];
    const key = JSON.stringify(rows);
    const box = $("senses");
    if (box.dataset.v === key) return;
    box.dataset.v = key;
    box.replaceChildren(...rows.map(([when, text]) => feedRow(when, text, "")));
  }

  // -------------------------------------------------------------- movement
  // Anime.js, only where motion carries meaning. Short, and never on text.
  const calm = matchMedia("(prefers-reduced-motion: reduce)").matches || !window.anime;
  const shown = {};
  function glide(id, value, apply, ms = 300) {
    const from = shown[id];
    if (from && from.to === value) return;
    if (calm || !from) { shown[id] = { v: value, to: value }; apply(value); return; }
    from.to = value;
    if (from.run) from.run.pause();
    from.run = anime.animate(from, { v: value, duration: ms, ease: "outQuad", onUpdate: () => apply(from.v) });
  }

  // --------------------------------------------------------------- actions
  function buildActions(list) {
    if (!Array.isArray(list)) return;
    ACTIONS = list;
    const box = $("actions");
    box.textContent = "";
    for (const a of list) {
      const b = document.createElement("button");
      b.className = "btn"; b.id = `action-${a.name}`; b.dataset.group = "move"; b.dataset.action = a.name;
      b.textContent = a.label; b.title = a.does;
      b.setAttribute("aria-label", `${a.label}: ${a.does}`);
      b.addEventListener("click", () => {
        flash(b);
        cmd({ type: "action", name: a.name }, `Action: ${a.label}`);
      });
      box.append(b);
    }
  }

  function buildSounds(list) {
    if (!Array.isArray(list)) return;
    const box = $("sounds");
    box.replaceChildren(box.firstElementChild, ...list.map((name) => {
      const b = document.createElement("button");
      b.className = "btn"; b.id = `sound-${name}`; b.dataset.group = "lights";    // like lights: works while moving
      b.textContent = cap(name);
      b.setAttribute("aria-label", `Play the sound ${name}, without moving`);
      b.addEventListener("click", () => { flash(b); cmd({ type: "sound", name }, `Sound: ${cap(name)}`); });
      return b;
    }));
  }

  function renderFaces(t) {
    const list = Array.isArray(t.faces) ? t.faces : [];
    const side = (f) => (f.x < 0.38 ? "left" : f.x > 0.62 ? "right" : "centre");
    const far = (f) => (f.h > 0.35 ? "near" : f.h < 0.12 ? "far" : "mid");
    setText("s-faces", t.face_status !== "ok" ? cap(t.face_status) || "—"
      : list.length ? `${list.length}, ${side(list[0])}, ${far(list[0])}` : "None");
    const box = $("faces");
    while (box.children.length > list.length) box.lastChild.remove();
    list.forEach((f, i) => {
      let d = box.children[i];
      if (!d) { d = document.createElement("div"); d.className = "face"; box.append(d); }
      d.style.left = `${(f.x - f.w / 2) * 100}%`;
      d.style.top = `${(f.y - f.h / 2) * 100}%`;
      d.style.width = `${f.w * 100}%`;
      d.style.height = `${f.h * 100}%`;
      setText(d, list.length > 1 ? `Face ${i + 1}` : "Face");
    });
  }

  // ------------------------------------------------------------ websocket
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      retryMs = 500;
      S.connected = true;
      sent = null;
      addLog("Connected to server", "ok");
      // a server restart also drops the MJPEG stream, and an <img> that
      // already loaded never fires "error" — so re-open video on every connect
      if (videoDecided && !S.mockVideo) loadVideo();
      render();
    };
    ws.onclose = () => {
      const was = S.connected;
      S.connected = false;
      S.role = null;
      S.task = S.speech = S.script = null;     // unknown now; don't show it running
      S.following = false;
      if (S.tel) S.tel.driving = null;
      clearHolding();
      clearInterval(driveTimer);
      driveTimer = null;
      driveSent = { fwd: 0, turn: 0 };
      pending = null;
      if (was) addLog("Disconnected from server — reconnecting", "error");
      else askForLogin();
      reconnectAt = Date.now() + retryMs;
      setTimeout(connect, retryMs);
      retryMs = Math.min(retryMs * 2, 8000);
      render();
    };
    ws.onerror = () => { /* onclose follows and handles reconnect */ };
    ws.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      switch (m.type) {
        case "telemetry": onTelemetry(m); break;
        case "state": onState(m); break;
        case "role": onRole(m.role); break;
        case "abilities": buildActions(m.actions); buildSounds(m.sounds); break;
        case "log":
          pending = null;
          addLog(String(m.msg ?? ""), m.level || "info", "dog", isNum(m.ts) ? m.ts * 1000 : Date.now());
          break;
        default: return;      // pong etc.
      }
      render();
    };
  }

  // refused without ever connecting: the password may have changed
  function askForLogin() {
    fetch("/", { redirect: "manual" })
      .then((r) => { if (r.type === "opaqueredirect") location.href = "/login"; })
      .catch(() => {});                      // server is down: keep retrying
  }

  function rawSend(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) { ws.send(JSON.stringify(obj)); return true; }
    return false;
  }

  /* Send one user command. `track` = expect a server reaction (state/log);
     if none arrives within 4 s the page says so in red, which is how a
     command the server doesn't understand becomes visible. */
  function cmd(obj, label, track = true) {
    obj = { ...obj, sent_at: Date.now() };    // server logs click -> arrival delay
    if (!rawSend(obj)) {
      addLog(`Not sent (disconnected): ${label}`, "error");
      sent = { label, at: Date.now(), noReply: true, offline: true };
      render();
      return false;
    }
    sent = { label, at: Date.now(), noReply: false };
    pending = track ? { label, at: Date.now() } : null;
    addLog(`Sent: ${label}`);
    render();
    return true;
  }

  // Heartbeat every 0.5 s from a Web Worker: browsers slow down page timers
  // when the window is hidden or covered (e.g. by an agent's own window), and
  // one late ping used to trip the 2 s watchdog. Worker timers keep pace.
  const ping = () => rawSend({ type: "ping", vis: document.visibilityState });
  try {
    const src = "setInterval(() => postMessage(0), 500);";
    const hb = new Worker(URL.createObjectURL(new Blob([src], { type: "text/javascript" })));
    hb.onmessage = ping;
  } catch (e) {
    setInterval(ping, 500);                 // fallback: plain page timer
  }

  // ------------------------------------------------------- server messages
  function onRole(role) {
    const prev = S.role;
    S.role = role === "driver" ? "driver" : "viewer";
    if (prev !== S.role) {
      addLog(S.role === "driver" ? "This page controls the dog (Driver)"
                                 : "This page is a Viewer: another tab is the Driver",
             S.role === "driver" ? "ok" : "error");
    }
  }

  function onState(m) {
    const lastAt = m.last ? m.last.at : null;
    if (pending && (lastAt !== S.last.at || m.task !== S.task || m.speech !== S.speech)) pending = null;
    if (typeof m.engaged === "boolean") S.engaged = m.engaged;
    if (isNum(m.speed)) S.speed = m.speed;
    if (isNum(m.sec_per_step)) S.secPerStep = m.sec_per_step;
    if ((m.task ?? null) !== S.task) S.progress = null;
    S.task = m.task ?? null;
    S.taskEta = S.task && isNum(m.task_eta_s) ? m.task_eta_s : null;
    if (S.task && isNum(m.task_elapsed_s)) S.taskStartLocal = Date.now() - m.task_elapsed_s * 1000;
    S.speech = m.speech ?? null;
    S.script = m.script ?? null;
    S.scriptLast = m.script_last ?? null;
    S.following = m.following === true;
    if (Array.isArray(m.senses)) S.senses = m.senses;
    if (Array.isArray(m.scan)) S.scan = m.scan;
    if (m.last) S.last = m.last;
    if (isNum(m.max_steps)) S.maxSteps = m.max_steps;
    if (isNum(m.drive_renew_s)) S.driveRenewMs = m.drive_renew_s * 1000;
    if (isNum(m.obstacle_cm)) S.obstacleCm = m.obstacle_cm;
  }

  let videoDecided = false;
  function onTelemetry(t) {
    S.tel = t;
    S.telAt = Date.now();
    // how old the data is when it lands (Mac and Pi clocks are NTP-synced)
    S.telLagMs = isNum(t.server_time) ? Date.now() - t.server_time * 1000 : null;
    S.progress = S.task && Array.isArray(t.progress) ? t.progress : null;
    if (typeof t.engaged === "boolean") S.engaged = t.engaged;
    if (Array.isArray(t.head) && Date.now() > headLocalUntil && !S.task) {
      headTarget = { yaw: Number(t.head[0]) || 0, pitch: Number(t.head[1]) || 0 };
    }
    if (!videoDecided) { videoDecided = true; S.mockVideo = t.mock === true; startVideo(S.mockVideo); }
    onCamera(t.camera);
  }

  // ----------------------------------------------------------------- video
  const video = $("video");
  let videoOk = false;
  let videoRetry = null;
  function startVideo(mock) {
    if (mock) {
      setVideo(false, "Mock mode has no camera. Everything else works.");
      return;
    }
    loadVideo();
  }
  const CABLE = "Restart the dog. If that doesn't help, turn it off and press the camera cable in at both ends.";
  const NO_CAMERA = {
    "not found": "The dog did not find its camera when it started. " + CABLE,
    stopped: "The camera stopped sending pictures. " + CABLE,
  };
  let cameraState = null;
  function onCamera(state) {
    if (state === cameraState || state === undefined) return;
    const back = NO_CAMERA[cameraState] && !NO_CAMERA[state];
    cameraState = state;
    if (NO_CAMERA[state]) { clearTimeout(videoRetry); setVideo(false, NO_CAMERA[state]); }
    else if (back && !S.mockVideo) loadVideo();
  }
  function loadVideo() {
    clearTimeout(videoRetry);
    if (NO_CAMERA[cameraState]) return;
    video.src = `/video?t=${Date.now()}`;
  }
  function setVideo(ok, reason) {
    videoOk = ok;
    $("video-off").hidden = ok;
    if (reason) setText("video-off-reason", reason);
  }
  video.addEventListener("load", () => {
    if (!NO_CAMERA[cameraState]) setVideo(true);
  });
  video.addEventListener("error", () => {
    if (NO_CAMERA[cameraState]) return;
    setVideo(false, "The camera picture is unavailable (camera offline or still starting). Retrying every 5 s.");
    videoRetry = setTimeout(loadVideo, 5000);
  });
  // some browsers don't fire `load` for MJPEG; a decoded frame is proof enough
  setInterval(() => {
    if (!videoOk && !NO_CAMERA[cameraState] && video.naturalWidth > 0) {
      setVideo(true);
    }
  }, 1000);

  $("video-reload").addEventListener("click", () => {
    if (S.mockVideo) { addLog("Reload video: mock mode has no camera", "warn"); return; }
    if (NO_CAMERA[cameraState]) { addLog("Reload video: no camera. " + CABLE, "error"); return; }
    addLog("Video reloaded");
    setVideo(false, "Opening the camera picture…");
    loadVideo();
  });

  // ---------------------------------------------------------------- gating
  /* Single source of truth for what is clickable and why. */
  function gate() {
    const g = { move: false, lights: false, voice: false, ctrl: false, msg: "", level: "", lock: "" };
    if (!S.connected) {
      g.msg = "Disconnected — reconnecting. All controls are disabled."; g.level = "bad"; g.lock = "Locked — offline";
      return g;
    }
    if (S.role !== "driver") {
      g.msg = S.role === "viewer" ? "Viewer — another tab is the driver. Controls are disabled here."
                                  : "Waiting for role from server…";
      g.level = "warn"; g.lock = "Locked — viewer";
      return g;
    }
    g.ctrl = true;
    const silent = S.telAt ? (Date.now() - S.telAt) / 1000 : 0;
    g.silent = silent > 2 ? `No news from the dog for ${silent.toFixed(0)} s. What you see is old, and commands may not arrive.` : "";
    g.voice = true;                      // while speaking, the button stops it
    g.lights = S.engaged;
    if (S.task) {
      g.msg = "Busy. Available now: E-STOP, STANDBY, Say, Lights. Wait until Now shows Idle.";
      g.level = "busy"; g.lock = "Locked — busy";
      return g;
    }
    if (S.script) {
      g.msg = "Busy with your command. Available now: E-STOP, STANDBY, Say, Lights. Wait until Now shows Idle.";
      g.level = "busy"; g.lock = "Locked — busy";
      return g;
    }
    if (!S.engaged) {
      g.msg = "Motors off. Click ENGAGE: the dog stands up and everything unlocks. Say works now; a command can start with engage;";
      g.level = "warn"; g.lock = "Locked — engage first";
      return g;
    }
    g.move = true;
    g.msg = "Ready. Everything on this page is available.";
    g.level = "ok";
    return g;
  }

  // ---------------------------------------------------------------- render
  function render() {
    const g = gate();
    const t = S.tel || {};
    const telFresh = Date.now() - S.telAt < 2000;

    // --- enable/disable
    for (const el of $$("[data-group]")) {
      const grp = el.dataset.group;
      // never lock a text box: focus would drop and the rest of what is being
      // typed would land on the page as shortcuts. Its button is locked instead
      if (isTextField(el)) continue;
      el.disabled = !(grp === "move" ? g.move : grp === "lights" ? g.lights
                    : grp === "voice" ? g.voice : grp === "ctrl" ? g.ctrl : true);
    }
    for (const el of $$("[data-steps]")) {
      el.disabled = !g.move || Number(el.dataset.steps) > S.maxSteps;
    }

    // --- status block
    document.body.classList.toggle("offline", !S.connected);
    document.body.classList.toggle("locked", !g.move);
    const ctl = $("st-control");
    setText(ctl, S.connected ? (S.engaged ? "ENGAGED" : "STANDBY") : "OFFLINE");
    ctl.className = S.connected ? (S.engaged ? "ok" : "warn") : "bad";
    setText("st-posture", { sit: "Sitting", stand: "Standing", lie: "Lying down" }[t.posture] || cap(t.posture) || "—");

    const now = nowText(t);
    setText("st-now", now);
    setCls("st-now-line", "busy", !now.startsWith("Idle"));
    renderProgress();

    const lb = $("st-last-badge");
    setText(lb, S.last.ok === true ? "OK" : S.last.stopped ? "STOPPED" : S.last.ok === false ? "FAILED" : "");
    lb.className = S.last.ok === true ? "ok" : S.last.stopped ? "warn" : S.last.ok === false ? "bad" : "";
    setText("st-last-text", (S.last.stopped ? String(S.last.text).replace(/^stopped /, "") : S.last.text) || "—");
    setText("st-last-age", isNum(S.last.at) ? ago(S.last.at * 1000) : "");

    // only worth reading when the server did not take the click
    const sentEl = $("st-sent");
    sentEl.hidden = !(sent && (sent.offline || sent.noReply || (sent.locked && Date.now() - sent.at < 8000)));
    if (sent && sent.locked) setText(sentEl, `"${sent.label}" was not sent: ${sent.locked}`);
    else if (sent) setText(sentEl, `"${sent.label}" ${sent.offline ? "was NOT SENT (disconnected)" : "got NO REPLY from server"}, ${ago(sent.at)}`);

    if (g.silent) { g.msg = g.silent; g.level = "bad"; }
    const gateEl = $("gate");
    setText(gateEl, g.msg);
    gateEl.className = "gate " + g.level;
    const lag = isNum(S.telLagMs) && S.telLagMs > 500 ? ` ${(S.telLagMs / 1000).toFixed(1)} s behind` : "";
    const hot = telFresh && isNum(t.cpu_temp) && t.cpu_temp >= 70 ? `computer hot, ${t.cpu_temp.toFixed(0)} °C` : "";
    setText("st-updated", !S.telAt ? "" : !telFresh ? `readings stale (${ago(S.telAt)})`
      : [lag ? `readings${lag}` : "", hot].filter(Boolean).join(", "));

    // --- engage toggle
    const eb = $("btn-engage");
    setText(eb, S.engaged ? "STANDBY" : "ENGAGE");
    eb.classList.toggle("is-engaged", S.engaged);
    eb.setAttribute("aria-label", S.engaged ? "Standby: lie down and release servos"
                                            : "Engage: power servos and stand up");

    // --- bottom bar link
    setCls("led", "on", S.connected); setCls("led", "off", !S.connected);
    setText("bar-link", S.connected ? `Connected, ${S.role === "driver" ? "Driver" : S.role === "viewer" ? "Viewer" : "…"}`
                                    : "Disconnected");

    // --- speed
    for (const b of $$("[data-speed]")) {
      setCls(b, "active", Number(b.dataset.speed) === S.speed);
    }

    renderSensors(t, g);
    $("follow-face").setAttribute("aria-pressed", String(!!S.following));
    for (const b of $$("[data-tilt]")) b.setAttribute("aria-pressed", String(S.engaged && t.tilt === Number(b.dataset.tilt)));
    const talk = $("say-button");
    setText(talk, S.speech ? "Stop talking" : "Speak");
    talk.setAttribute("aria-label", S.speech ? "Stop talking now" : "Say the text out loud");
    renderFaces(t);
    renderSenses();
    renderTimeline();
    renderHud(t);
  }

  // one line for everything in progress; "Idle" = ready for the next command
  function nowText(t) {
    if (!S.connected) return "Unknown, disconnected";
    const c = S.script;
    const line = c ? `Command ${c.step}/${c.of}: ${c.doing}` : "";
    return [line, c ? "" : S.task, driveText(t), c ? "" : S.speech].filter(Boolean).join(" · ")
      || (S.following ? "Idle, following face" : "Idle");
  }

  // "clear" = the sensor heard no echo within its ~3 m range: nothing close
  function distText(t) {
    if (isNum(t.distance_cm)) return t.distance_cm.toFixed(0);
    return t.distance_status === "clear" ? ">290" : "—";
  }

  // "step 1/3 · 2.1 s of ~4.5 s" while the body works; "" when idle
  function progressText() {
    if (!S.task || !S.taskStartLocal) return "";
    const el = Math.max(0, (Date.now() - S.taskStartLocal) / 1000);
    const parts = [];
    if (S.progress) parts.push(S.progress[1] ? `step ${S.progress[0]}/${S.progress[1]}` : `step ${S.progress[0]}`);
    parts.push(S.taskEta ? `${el.toFixed(1)} s of ~${S.taskEta.toFixed(1)} s` : `${el.toFixed(1)} s`);
    if (S.taskEta && el > S.taskEta * 1.5 + 1) parts.push("taking longer than expected");
    return parts.join(" · ");
  }

  function renderProgress() {
    const bar = $("st-progress"), txt = progressText();
    setText("st-progress-text", txt);
    setCls(bar, "on", !!txt);
    const el = (Date.now() - S.taskStartLocal) / 1000;
    const frac = !txt ? 0 : S.taskEta ? Math.min(1, el / S.taskEta) : 1;
    $("st-progress-fill").style.transform = `scaleX(${frac.toFixed(3)})`;
    bar.setAttribute("aria-valuenow", String(Math.round(frac * 100)));
  }

  // steps of the typed line, over the picture while it runs and 8 s after
  function renderTimeline() {
    const run = S.script, last = S.scriptLast;
    const c = run || (last && Date.now() - last.at * 1000 < 8000 && !S.task && !(S.last.at - last.at > 1) ? last : null);
    const box = $("timeline");
    const names = c && c.steps && c.steps.length > 1 ? c.steps : null;
    box.hidden = !names;
    if (!names) return;
    const key = JSON.stringify([names, c.step, !!run, c.ok]);
    if (box.dataset.v === key) return;
    box.dataset.v = key;
    // a long line shows the six steps around the current one
    const from = clamp(c.step - 4, 0, Math.max(0, names.length - 6));
    box.replaceChildren(...names.slice(from, from + 6).map((name, k) => {
      const n = from + k + 1, li = document.createElement("li");
      li.className = n < c.step || (n === c.step && !run && c.ok) ? "done"
        : n > c.step ? "todo" : run ? "doing" : "failed";
      li.textContent = `${n}. ${name}`;
      return li;
    }));
  }

  // fraction 0..1 of a dial; null = no reading
  function dial(id, frac) {
    glide(`g-${id}`, frac === null ? 0 : clamp(frac, 0, 1), (v) => {
      $(`g-${id}`).style.strokeDasharray = `${(v * 100).toFixed(1)} 200`;
    });
  }

  function renderSensors(t, g) {
    const dist = t.distance_cm;
    const obstacle = isNum(dist) && dist > 0 && dist < S.obstacleCm;

    const dTxt = distText(t);
    setText("s-dist", dTxt);
    setText("s-dist-unit", dTxt === "—" ? "no reading" : dTxt === ">290" ? "cm, clear" : "cm");
    dial("dist", isNum(dist) ? dist / 300 : dTxt === ">290" ? 1 : null);
    setCls("tile-dist", "alert", obstacle);
    setText("s-heading", isNum(t.heading) ? sided(t.heading, "right", "left") : "—");
    const tilted = isNum(t.pitch) && isNum(t.roll) && Math.max(Math.abs(t.pitch), Math.abs(t.roll)) >= 15
      ? `, tilted ${signed(t.pitch)}° / ${signed(t.roll)}°` : "";

    const up = t.upright;
    setText("s-upright", up === true ? `Yes${tilted}` : up === false ? "FALLEN" : "—");
    setCls("tile-upright", "alert", up === false);

    const touch = t.touch;
    setText("s-touch", touch == null ? "—" : (TOUCH_NAMES[touch] || String(touch)));

    const heard = t.sound_detected === true && isNum(t.sound_angle);
    setText("s-sound", heard ? `${Math.round(t.sound_angle)}°, ${directionWord(t.sound_angle)}` : S.engaged ? "Quiet" : "—");

    setText("s-batt", isNum(t.battery_pct) ? String(t.battery_pct) : "—");
    dial("batt", isNum(t.battery_pct) ? t.battery_pct / 100 : null);
    setText("s-batt-v", isNum(t.battery_v) ? `%, ${t.battery_v.toFixed(2)} V` : "");
    setCls("tile-batt", "alert", isNum(t.battery_pct) && t.battery_pct < 20);
    setCls("tile-batt", "caution", isNum(t.battery_pct) && t.battery_pct >= 20 && t.battery_pct < 40);


    const lt = t.light;
    setText("light-current", !lt || !lt.color ? "—" : lt.color === "black" ? "Off"
      : `${COLOR_NAMES[lt.color] || lt.color}, ${STYLE_NAMES[lt.style] || lt.style || ""}`);
    // the colour that is on stays marked
    for (const b of $$("[data-color]")) setCls(b, "active", S.engaged && !!t.light && t.light.color === b.dataset.color);

    // head readout
    const hd = Array.isArray(t.head) ? t.head : null;
    const tilt = Number(t.tilt) || 0;
    setText("head-now", hd ? [sided(hd[0], "left", "right", "straight"), sided(hd[1], "up", "down", "level"),
      tilt ? `tilted ${sided(tilt, "right", "left")}` : ""].filter(Boolean).join(", ") : "");
  }

  // positive yaw = head turned left, positive pitch = head up
  function renderHud(t) {
    const dist = t.distance_cm;
    const obstacle = isNum(dist) && dist > 0 && dist < S.obstacleCm;
    setCls("stage", "obstacle", obstacle);
    $("hud-obstacle").hidden = !obstacle;
    if (obstacle) setText("hud-obstacle", `Obstacle ahead, ${dist.toFixed(0)} cm`);

    $("hud-mock").hidden = t.mock !== true;

    renderRadar(t);
  }

  // top view: straight up = where the body points; 96 units = 3 m
  function renderRadar(t) {
    const yaw = Array.isArray(t.head) ? Number(t.head[0]) || 0 : 0;   // + = left
    glide("r-head", -yaw, (v) => {
      $("r-head").setAttribute("transform", `rotate(${v.toFixed(1)})`);
      $("r-dist").setAttribute("transform", `rotate(${v.toFixed(1)})`);
    });
    const d = isNum(t.distance_cm) ? t.distance_cm : null;
    const dist = $("r-dist");
    dist.toggleAttribute("hidden", d === null);
    if (d !== null) {
      const y = -Math.min(94, (d / 300) * 96);
      dist.children[0].setAttribute("y2", y);
      dist.children[1].setAttribute("y", y - 2);
      dist.setAttribute("class", d < S.obstacleCm ? "near" : "");
    }
    // the last scan: a dot where something is, an open ring at the rim where it was clear
    const scan = $("r-scan"), marks = JSON.stringify(S.scan || []);
    if (scan.dataset.v !== marks) {
      scan.dataset.v = marks;
      scan.innerHTML = (S.scan || []).map((p) => `<circle transform="rotate(${-p.yaw})" cy="${-(p.cm === null ? 88 : Math.min(94, p.cm / 300 * 96))}" r="${p.cm === null ? 4 : 5}" class="r-scan${p.cm === null ? " clear" : ""}"/>`).join("");
    }
    const heard = t.sound_detected === true && isNum(t.sound_angle);
    $("r-sound").toggleAttribute("hidden", !heard);
    if (heard) $("r-sound").setAttribute("transform", `rotate(${t.sound_angle})`);
    const list = Array.isArray(t.faces) ? t.faces : [];
    const key = JSON.stringify([yaw, list]);
    const box = $("r-face");
    if (box.dataset.v !== key) {
      box.dataset.v = key;
      box.innerHTML = list.map((f) =>
        `<g transform="rotate(${-yaw + (f.x - 0.5) * 54}) translate(0 -62)"><circle r="7" class="r-face"/></g>`).join("");
    }
    const p = String(t.posture || "").startsWith("l") ? "lie" : String(t.posture || "");
    const wire = $("wire");
    if (wire.dataset.posture !== p) {
      wire.dataset.posture = p;
      const lines = wire.querySelectorAll(`.p-${p || "none"} > *`);
      if (!calm && lines.length) {                       // redraw = the posture changed
        for (const l of lines) l.setAttribute("pathLength", "1");
        anime.animate(lines, { strokeDasharray: ["0 1", "1 0"], duration: 420, ease: "outQuad" });
      }
    }
    setCls(wire, "on", S.engaged);
  }

  function driveText(t) {
    if (!t || !t.driving) return "";
    const secs = isNum(t.drive_elapsed_s) ? ` · ${t.drive_elapsed_s.toFixed(1)} s` : "";
    return `Driving ${t.driving} (hold)${secs}`;
  }

  // --------------------------------------------------------------- controls
  function flash(btn) {
    btn.classList.add("flash");
    setTimeout(() => btn.classList.remove("flash"), 180);
  }

  // a click on a locked control: say why nothing happened
  function refuse(label) {
    const g = gate();
    const why = !S.connected ? "disconnected" : S.role !== "driver" ? "another tab is the driver"
      : S.task || S.script ? "the dog is busy, wait for Idle" : !S.engaged ? "click ENGAGE first" : g.msg;
    addLog(`Not sent: ${label}. ${cap(why)}`, "warn");
    sent = { label, at: Date.now(), noReply: false, locked: why };
    render();
  }
  document.querySelector(".controls").addEventListener("click", (e) => {
    if (e.target.closest("button, input, label")) return;
    const b = $$(".controls .btn:disabled").find((el) => {
      const r = el.getBoundingClientRect();
      return e.clientX >= r.left && e.clientX <= r.right && e.clientY >= r.top && e.clientY <= r.bottom;
    });
    if (b) refuse(b.textContent.trim());
  });

  // steps-per-click selector (local setting)
  for (const b of $$("[data-steps]")) {
    b.addEventListener("click", () => {
      steps = Number(b.dataset.steps);
      for (const o of $$("[data-steps]")) o.setAttribute("aria-pressed", String(o === b));
    });
  }

  const STEP_BUTTONS = {
    "move-forward": ["forward", "Walk forward"],
    "move-backward": ["backward", "Walk backward"],
    "move-left": ["left", "Turn left"],
    "move-right": ["right", "Turn right"],
  };
  /* Click = walk N steps (what a screen-reading agent does).
     Press and hold >= HOLD_MS = drive until released (for people).
     Two buttons held at once on a touch screen mix, like W+A. */
  for (const [id, [dir, name]] of Object.entries(STEP_BUTTONS)) {
    const b = $(id);
    let timer = null, wasHold = false;
    b.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || b.disabled) return;
      wasHold = false;
      try { b.setPointerCapture(e.pointerId); } catch (_) {}
      timer = setTimeout(() => {
        timer = null;
        wasHold = true;
        b.classList.add("holding");
        heldButtons.add(dir);
        sendDrive();
      }, HOLD_MS);
    });
    const release = () => {
      if (timer) { clearTimeout(timer); timer = null; }
      if (heldButtons.has(dir)) {
        heldButtons.delete(dir);
        b.classList.toggle("holding", false);
        sendDrive();
      }
    };
    b.addEventListener("pointerup", release);
    b.addEventListener("pointercancel", release);
    b.addEventListener("lostpointercapture", release);
    b.addEventListener("contextmenu", (e) => e.preventDefault());   // long-press on touch
    b.addEventListener("click", (e) => {
      if (wasHold) { wasHold = false; return; }    // that press was a hold, not a click
      flash(e.currentTarget);
      cmd({ type: "step", dir, count: steps }, `${name} ${steps} step${steps > 1 ? "s" : ""}`);
    });
  }

  for (const b of $$("[data-deg]")) {
    b.addEventListener("click", () => {
      flash(b);
      const deg = Number(b.dataset.deg);
      const label = deg === 180 ? "Turn 180°" : deg < 0 ? `Turn left ${-deg}°` : `Turn right ${deg}°`;
      cmd({ type: "turn", degrees: deg }, label);
    });
  }
  $("reset-heading").addEventListener("click", (e) => {
    flash(e.currentTarget);
    cmd({ type: "reset_heading" }, "Reset heading");
  });

  // head pad: 15° per click, local target clamped to the servo limits
  const HEAD_MOVES = {
    "head-up": [0, +HEAD_STEP, "up"], "head-down": [0, -HEAD_STEP, "down"],
    "head-left": [+HEAD_STEP, 0, "left"], "head-right": [-HEAD_STEP, 0, "right"],
  };
  for (const [id, [dy, dp, word]] of Object.entries(HEAD_MOVES)) {
    $(id).addEventListener("click", (e) => {
      flash(e.currentTarget);
      const yaw = clamp(headTarget.yaw + dy, -YAW_LIMIT, YAW_LIMIT);
      const pitch = clamp(headTarget.pitch + dp, -PITCH_LIMIT, PITCH_LIMIT);
      if (yaw === headTarget.yaw && pitch === headTarget.pitch) {
        addLog(`Head already at its ${word} limit (yaw ±${YAW_LIMIT}°, pitch ±${PITCH_LIMIT}°) — nothing sent`, "error");
        sent = { label: `Head ${word} (at limit, not sent)`, at: Date.now(), noReply: false };
        render();
        return;
      }
      headTarget = { yaw, pitch };
      headLocalUntil = Date.now() + 1500;
      cmd({ type: "head", yaw, pitch }, `Look ${word}`);
    });
  }
  $("head-center").addEventListener("click", (e) => {
    flash(e.currentTarget);
    headTarget = { yaw: 0, pitch: 0 };
    headLocalUntil = Date.now() + 1500;
    cmd({ type: "head_reset" }, "Head center");
  });

  for (const b of $$("[data-look]")) {
    b.addEventListener("click", () => {
      flash(b);
      cmd({ type: "look_at", target: b.dataset.look }, b.textContent);
    });
  }

  for (const b of $$("[data-turnto]")) {
    b.addEventListener("click", () => {
      flash(b);
      cmd({ type: "turn_to", target: b.dataset.turnto }, `Turn to ${b.dataset.turnto}`);
    });
  }
  // tilts 20°; the same click again levels the head
  for (const b of $$("[data-tilt]")) {
    b.addEventListener("click", () => {
      flash(b);
      const want = Number(b.dataset.tilt), now = Number(S.tel.tilt) || 0;
      cmd({ type: "tilt", degrees: now === want ? 0 : want }, now === want ? "Level the head" : b.textContent);
    });
  }
  $("scan").addEventListener("click", (e) => { flash(e.currentTarget); cmd({ type: "scan" }, "Scan around"); });

  $("follow-face").addEventListener("click", (e) => {
    flash(e.currentTarget);
    cmd({ type: "follow", on: !S.following }, S.following ? "Stop following" : "Follow face");
  });

  // click in the picture = point the head there
  $("view").addEventListener("click", (e) => {
    const r = $("view").getBoundingClientRect();
    const x = clamp((e.clientX - r.left) / r.width, 0, 1), y = clamp((e.clientY - r.top) / r.height, 0, 1);
    if (!gate().move) {
      refuse("Look there");
      return;
    }
    cmd({ type: "look", x, y }, `Look at picture point ${Math.round(x * 100)}% across, ${Math.round(y * 100)}% down`);
  });

  $("command-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = $("command-input");
    const text = input.value.trim();
    if (!text) { addLog("Command: type something first, for example: sit; say Hello", "error"); return; }
    if ($("command-run").disabled) return;
    if (cmd({ type: "command", text }, `Command "${text.length > 60 ? text.slice(0, 60) + "…" : text}"`)) input.value = "";
  });

  $("say-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = $("say-input");
    if (S.speech) { cmd({ type: "hush" }, "Stop talking"); return; }
    const text = input.value.replace(/\s+/g, " ").trim().slice(0, 200);
    if (!text) { addLog("Say: type some text first", "error"); return; }
    if ($("say-button").disabled) return;
    if (cmd({ type: "say", text }, `Say "${text.length > 50 ? text.slice(0, 50) + "…" : text}"`)) input.value = "";
  });

  for (const b of $$("[data-style]")) {
    b.addEventListener("click", () => {
      lightStyle = b.dataset.style;
      for (const o of $$("[data-style]")) o.setAttribute("aria-pressed", String(o === b));
      const color = S.tel.light && S.tel.light.color;
      if (color && color !== "black") cmd({ type: "light", style: lightStyle, color }, `Lights ${COLOR_NAMES[color]} · ${STYLE_NAMES[lightStyle]}`);
    });
  }
  for (const b of $$("[data-color]")) {
    b.addEventListener("click", () => {
      flash(b);
      const color = b.dataset.color;
      const style = color === "black" ? "monochromatic" : lightStyle;
      const label = color === "black" ? "Lights off" : `Lights ${COLOR_NAMES[color]} · ${STYLE_NAMES[style]}`;
      cmd({ type: "light", style, color }, label);
    });
  }

  $("btn-engage").addEventListener("click", (e) => {
    flash(e.currentTarget);
    if (S.engaged) cmd({ type: "standby" }, "Standby");
    else cmd({ type: "engage" }, "Engage");
  });

  function estop(source) {
    stopDriving();
    cmd({ type: "estop" }, source ? `E-STOP (${source})` : "E-STOP");
  }
  $("btn-estop").addEventListener("click", () => estop());

  for (const b of $$("[data-speed]")) {
    b.addEventListener("click", () => {
      flash(b);
      S.speed = Number(b.dataset.speed);
      S.secPerStep = secPerStep(S.speed);
      cmd({ type: "speed", value: S.speed },
          `Speed ${b.textContent.trim()} s per step`, false);
    });
  }

  // guide overlay
  const overlay = $("guide-overlay");
  function openGuide() {
    const f = $("guide-frame");
    if (f.getAttribute("src") === "about:blank") f.src = f.dataset.guide;
    overlay.hidden = false;
    $("guide-close").focus();
  }
  function closeGuide() { overlay.hidden = true; $("btn-guide").focus(); }
  $("btn-guide").addEventListener("click", openGuide);
  $("guide-close").addEventListener("click", closeGuide);

  // -------------------------------------------------------------- keyboard
  // ------------------------------------------------ hold-to-drive (people)
  const heldKeys = new Set();      // "w" "a" "s" "d"
  const keyTimers = {};            // keys down, not yet counted as held
  const heldButtons = new Set();   // "forward" "backward" "left" "right"
  let driveSent = { fwd: 0, turn: 0 };
  let driveTimer = null;

  function isTextField(el) {
    if (!el) return false;
    if (el.tagName === "TEXTAREA" || el.isContentEditable) return true;
    if (el.tagName === "INPUT") return !["range", "button", "checkbox", "radio", "submit"].includes(el.type);
    return false;
  }

  function driveIntent() {
    const on = (key, dir) => heldKeys.has(key) || heldButtons.has(dir);
    return {
      fwd: (on("w", "forward") ? 1 : 0) - (on("s", "backward") ? 1 : 0),
      turn: (on("d", "right") ? 1 : 0) - (on("a", "left") ? 1 : 0),
    };
  }
  function intentName({ fwd, turn }) {
    if (!fwd) return turn < 0 ? "turning left" : "turning right";
    const base = fwd > 0 ? "forward" : "backward";
    return turn ? `${base}-${turn < 0 ? "left" : "right"}` : base;
  }
  function clearHolding() {
    for (const k in keyTimers) { clearTimeout(keyTimers[k]); keyTimers[k] = null; }
    heldKeys.clear();
    heldButtons.clear();
    for (const b of $$(".btn-move.holding")) b.classList.toggle("holding", false);
  }
  /* Send the held control when it changes, then renew it every
     S.driveRenewMs while anything is held. The server walks only while
     renewals keep arriving, so a lost release can't leave the dog walking. */
  function sendDrive() {
    let it = driveIntent();
    if ((it.fwd || it.turn) && !gate().move) {
      addLog(`Hold ignored — ${gate().msg}`, "error");
      clearHolding();
      it = { fwd: 0, turn: 0 };
    }
    if (it.fwd !== driveSent.fwd || it.turn !== driveSent.turn) {
      if (rawSend({ type: "drive", fwd: it.fwd, turn: it.turn, sent_at: Date.now() })) {
        addLog(it.fwd || it.turn ? `Hold: ${intentName(it)} (release to stop)` : "Hold released", "info");
        driveSent = it;
      }
    }
    clearInterval(driveTimer);
    driveTimer = null;
    if (driveSent.fwd || driveSent.turn) {
      driveTimer = setInterval(() => {
        rawSend({ type: "drive", fwd: driveSent.fwd, turn: driveSent.turn });
      }, S.driveRenewMs || 250);
    }
  }
  function stopDriving() {
    const was = heldKeys.size || heldButtons.size || driveSent.fwd || driveSent.turn;
    clearHolding();
    if (was) sendDrive();
  }

  function press(id) {
    const b = $(id);
    if (!b) return;
    if (b.disabled) { addLog(`Key ignored — ${gate().msg}`, "error"); return; }
    b.click();
  }

  window.addEventListener("keydown", (e) => {
    // macOS never reports a letter's release while Cmd is down: end any hold
    if (e.metaKey || e.ctrlKey || e.altKey) { stopDriving(); return; }
    if (e.key === "Escape" && !overlay.hidden) { closeGuide(); return; }
    // in a text box Space types a space, unless the box is still empty
    if (isTextField(e.target) && (e.isComposing || e.key !== " " || e.target.value)) return;
    const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;

    if (k === " ") { e.preventDefault(); if (!e.repeat) estop("Space key"); return; }
    if (k in DRIVE_KEYS) {
      e.preventDefault();
      if (e.repeat || keyTimers[k]) return;
      // a typed letter is a tap; only a key that stays down walks
      keyTimers[k] = setTimeout(() => { keyTimers[k] = null; heldKeys.add(k); sendDrive(); },
                                heldKeys.size ? 0 : KEY_HOLD_MS);
      return;
    }
    if (k.startsWith("Arrow")) {
      e.preventDefault();
      if (e.repeat) return;                                 // one press = one 15° step
      press({ ArrowUp: "head-up", ArrowDown: "head-down", ArrowLeft: "head-left", ArrowRight: "head-right" }[k]);
      return;
    }
    if (e.repeat) return;
    if (k === "r") return press("head-center");
    if (k === "/") { e.preventDefault(); $("command-input").focus(); }
  });

  window.addEventListener("keyup", (e) => {
    if (e.key === " ") { e.preventDefault(); return; }    // don't let Space "click" a focused button
    const k = e.key.length === 1 ? e.key.toLowerCase() : e.key;
    if (keyTimers[k]) { clearTimeout(keyTimers[k]); keyTimers[k] = null; }
    if (k in DRIVE_KEYS && heldKeys.has(k)) {
      heldKeys.delete(k);
      sendDrive();
    }
  });

  // stop if the window loses focus mid-drive
  window.addEventListener("blur", stopDriving);
  document.addEventListener("visibilitychange", () => { if (document.hidden) stopDriving(); });

  // ------------------------------------------------------------ timers
  setInterval(() => {
    const halt = pending && pending.label.startsWith("E-STOP");
    if (halt && Date.now() - pending.at > 1500) {
      addLog("No answer to E-STOP. Press it again; if the dog still moves, switch it off by hand", "error");
      if (sent && sent.label === pending.label) sent.noReply = true;
      pending = null;
    } else if (pending && Date.now() - pending.at > NO_REPLY_MS) {
      const why = S.role === "viewer" ? "viewer tabs cannot command; the server ignored it"
                                      : "the server may not support this command yet";
      addLog(`No reply to "${pending.label}" after ${NO_REPLY_MS / 1000} s — ${why}`, "error");
      if (sent && sent.label === pending.label) sent.noReply = true;
      pending = null;
    }
    render();   // refresh "N s ago" ages and stale-telemetry markers
  }, 500);

  // ------------------------------------------------------------- start
  addLog("Console loaded — connecting…", "info");
  render();
  connect();
})();
