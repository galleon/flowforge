/*
 * Flowforge chat widget: a button in the corner of your page that opens an assistant's chat.
 *
 *   <script src="https://<flowforge>/widget.js" data-key="<assistant key>" async></script>
 *
 * Options (attributes of the script tag): data-color (button color, CSS), data-label (button
 * tooltip), data-position ("right", the default, or "left").
 */
(function () {
  var script = document.currentScript;
  if (!script || !script.dataset.key || window.__flowforgeChat) return;
  window.__flowforgeChat = true;
  var origin = new URL(script.src).origin;
  var key = script.dataset.key;
  var color = script.dataset.color || "#d9622b";
  var side = script.dataset.position === "left" ? "left" : "right";
  var label = script.dataset.label || "Chat with us";

  var css =
    ".ffc-btn{position:fixed;bottom:20px;" + side + ":20px;width:56px;height:56px;border-radius:50%;border:0;cursor:pointer;" +
    "background:" + color + ";color:#fff;box-shadow:0 4px 18px rgba(0,0,0,.22);z-index:2147483000;display:grid;place-items:center;" +
    "transition:transform .15s}.ffc-btn:hover{transform:scale(1.06)}.ffc-btn:focus-visible{outline:3px solid " + color + ";outline-offset:3px}" +
    ".ffc-btn svg{width:26px;height:26px}" +
    ".ffc-panel{position:fixed;bottom:88px;" + side + ":20px;width:380px;height:min(620px,calc(100vh - 110px));border:0;" +
    "border-radius:14px;box-shadow:0 8px 40px rgba(0,0,0,.25);z-index:2147483000;background:#fff;color-scheme:normal;display:none}" +
    ".ffc-panel.open{display:block}" +
    "@media (max-width:480px){.ffc-panel{inset:0;width:100%;height:100%;border-radius:0}.ffc-open .ffc-btn{display:none}}";
  var style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);

  var chat = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M4 5h16v11H10l-6 4z"/></svg>';
  var close = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
  var btn = document.createElement("button");
  btn.className = "ffc-btn";
  btn.type = "button";
  btn.setAttribute("aria-label", label);
  btn.title = label;
  btn.innerHTML = chat;
  var frame = null;

  function toggle(open) {
    if (open && !frame) {
      frame = document.createElement("iframe");
      frame.className = "ffc-panel";
      frame.title = label;
      frame.allow = "microphone 'src'";
      frame.src = origin + "/c/" + encodeURIComponent(key) + "?embed=1";
      document.body.appendChild(frame);
    }
    if (!frame) return;
    frame.classList.toggle("open", open);
    document.documentElement.classList.toggle("ffc-open", open);
    btn.innerHTML = open ? close : chat;
    btn.setAttribute("aria-expanded", String(open));
    if (open) {
      frame.focus();
      if (frame.contentWindow) frame.contentWindow.postMessage({ type: "flowforge-chat:shown" }, origin);
    }
    else if (frame.contentWindow) frame.contentWindow.postMessage({ type: "flowforge-chat:hidden" }, origin);
  }

  btn.addEventListener("click", function () { toggle(!(frame && frame.classList.contains("open"))); });
  window.addEventListener("message", function (e) {
    if (e.origin === origin && e.data && e.data.type === "flowforge-chat:close") { toggle(false); btn.focus(); }
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && frame && frame.classList.contains("open")) toggle(false);
  });
  (document.body ? Promise.resolve() : new Promise(function (r) { document.addEventListener("DOMContentLoaded", r); }))
    .then(function () { document.body.appendChild(btn); });
})();
