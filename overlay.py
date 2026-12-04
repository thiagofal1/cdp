"""Trusted-Types-safe visual agent cursor overlay injected via CDP."""

import json

OVERLAY_BOOTSTRAP_JS = r"""
(() => {
  if (window.__cdpAgentCursor && window.__cdpAgentCursor.__v === 1) {
    return;
  }

  const HOST_ID = "__cdp_agent_overlay_host__";
  const SVG_NS = "http://www.w3.org/2000/svg";

  let host = null;
  let shadow = null;
  let frameEl = null;
  let pointerWrap = null;
  let labelEl = null;
  let rippleLayer = null;
  let currentX = 120;
  let currentY = 120;
  let currentLabel = "Agente operando";
  let visible = false;

  function ensureMounted() {
    const root = document.documentElement || document.body;
    if (!root) return false;

    if (host && host.isConnected && shadow) {
      return true;
    }

    const existing = document.getElementById(HOST_ID);
    if (existing) existing.remove();

    host = document.createElement("div");
    host.id = HOST_ID;
    host.setAttribute("data-cdp-agent-overlay", "true");
    host.style.cssText =
      "position:fixed;inset:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483647;display:none;";

    shadow = host.attachShadow({ mode: "open" });

    const style = document.createElement("style");
    style.textContent = [
      ":host{all:initial;}",
      ".cdp-frame{position:fixed;inset:0;pointer-events:none;box-sizing:border-box;border:2px solid rgba(37,99,235,0.65);box-shadow:inset 0 0 18px rgba(37,99,235,0.18);transition:opacity 180ms ease;}",
      ".cdp-ripples{position:fixed;inset:0;pointer-events:none;overflow:hidden;}",
      ".cdp-pointer{position:fixed;top:0;left:0;pointer-events:none;will-change:transform;transition:transform 220ms cubic-bezier(0.22,1,0.36,1);display:flex;align-items:flex-start;gap:4px;}",
      ".cdp-svg{width:24px;height:24px;filter:drop-shadow(0 2px 4px rgba(0,0,0,0.35));flex-shrink:0;}",
      ".cdp-badge{margin-top:16px;padding:3px 9px;border-radius:999px;background:rgba(15,23,42,0.92);color:#f8fafc;border:1px solid rgba(59,130,246,0.7);font:600 11px/1.2 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;white-space:nowrap;box-shadow:0 4px 12px rgba(0,0,0,0.28);display:flex;align-items:center;gap:6px;}",
      ".cdp-dot{width:7px;height:7px;border-radius:50%;background:#38bdf8;box-shadow:0 0 8px #38bdf8;animation:cdp-pulse 1.4s ease-in-out infinite;}",
      ".cdp-ripple{position:fixed;width:18px;height:18px;margin:-9px 0 0 -9px;border-radius:50%;border:2px solid #2563eb;background:rgba(59,130,246,0.25);pointer-events:none;animation:cdp-ripple 480ms cubic-bezier(0.22,1,0.36,1) forwards;}",
      "@keyframes cdp-pulse{0%,100%{opacity:1;transform:scale(1);}50%{opacity:0.45;transform:scale(0.8);}}",
      "@keyframes cdp-ripple{0%{opacity:0.95;transform:scale(0.4);}100%{opacity:0;transform:scale(2.8);}}"
    ].join("");
    shadow.appendChild(style);

    frameEl = document.createElement("div");
    frameEl.className = "cdp-frame";
    shadow.appendChild(frameEl);

    rippleLayer = document.createElement("div");
    rippleLayer.className = "cdp-ripples";
    shadow.appendChild(rippleLayer);

    pointerWrap = document.createElement("div");
    pointerWrap.className = "cdp-pointer";
    pointerWrap.style.transform = `translate3d(${currentX}px, ${currentY}px, 0)`;

    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "cdp-svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", "M4 2.5L20.5 11.2L13.1 13.4L10.3 20.8L4 2.5Z");
    path.setAttribute("fill", "#2563eb");
    path.setAttribute("stroke", "#ffffff");
    path.setAttribute("stroke-width", "1.8");
    path.setAttribute("stroke-linejoin", "round");
    svg.appendChild(path);

    const badge = document.createElement("div");
    badge.className = "cdp-badge";
    const dot = document.createElement("span");
    dot.className = "cdp-dot";
    labelEl = document.createElement("span");
    labelEl.textContent = currentLabel;
    badge.appendChild(dot);
    badge.appendChild(labelEl);

    pointerWrap.appendChild(svg);
    pointerWrap.appendChild(badge);
    shadow.appendChild(pointerWrap);

    root.appendChild(host);
    return true;
  }

  function applyState() {
    if (!ensureMounted()) return;
    host.style.display = visible ? "block" : "none";
    labelEl.textContent = currentLabel;
    pointerWrap.style.transform = `translate3d(${currentX}px, ${currentY}px, 0)`;
  }

  function spawnRipple(x, y) {
    if (!ensureMounted()) return;
    const ripple = document.createElement("div");
    ripple.className = "cdp-ripple";
    ripple.style.left = `${x}px`;
    ripple.style.top = `${y}px`;
    rippleLayer.appendChild(ripple);
    window.setTimeout(() => ripple.remove(), 520);
  }

  const api = {
    __v: 1,
    show(label, x, y) {
      if (typeof label === "string" && label.trim()) currentLabel = label.trim();
      if (typeof x === "number" && Number.isFinite(x)) currentX = x;
      if (typeof y === "number" && Number.isFinite(y)) currentY = y;
      visible = true;
      applyState();
      return { visible, x: currentX, y: currentY, label: currentLabel };
    },
    move(x, y, label) {
      if (typeof label === "string" && label.trim()) currentLabel = label.trim();
      if (typeof x === "number" && Number.isFinite(x)) currentX = x;
      if (typeof y === "number" && Number.isFinite(y)) currentY = y;
      visible = true;
      applyState();
      return { visible, x: currentX, y: currentY, label: currentLabel };
    },
    click(x, y, label) {
      if (typeof label === "string" && label.trim()) currentLabel = label.trim();
      if (typeof x === "number" && Number.isFinite(x)) currentX = x;
      if (typeof y === "number" && Number.isFinite(y)) currentY = y;
      visible = true;
      applyState();
      spawnRipple(currentX, currentY);
      return { visible, x: currentX, y: currentY, label: currentLabel };
    },
    hide() {
      visible = false;
      if (host) host.style.display = "none";
      return { visible };
    },
    status() {
      return { visible, x: currentX, y: currentY, label: currentLabel };
    }
  };

  window.__cdpAgentCursor = api;

  if (window.__cdpAgentAutoShow) {
    const cfg = window.__cdpAgentAutoShow;
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => api.show(cfg.label, cfg.x, cfg.y), { once: true });
    } else {
      api.show(cfg.label, cfg.x, cfg.y);
    }
  }
})();
"""


def build_persist_script(label: str = "Agente operando", x: float = 120, y: float = 120) -> str:
    """Return JS suitable for Page.addScriptToEvaluateOnNewDocument."""
    cfg = json.dumps({"label": label, "x": x, "y": y}, ensure_ascii=False)
    return f"window.__cdpAgentAutoShow = {cfg};\n{OVERLAY_BOOTSTRAP_JS}"


def build_action_script(action: str, label: str | None = None, x: float | None = None, y: float | None = None) -> str:
    """Return JS that ensures the overlay is bootstrapped and runs an action."""
    if action == "show":
        args = f"{json.dumps(label)}, {json.dumps(x)}, {json.dumps(y)}"
        call = f"window.__cdpAgentCursor.show({args})"
    elif action == "move":
        args = f"{json.dumps(x)}, {json.dumps(y)}, {json.dumps(label)}"
        call = f"window.__cdpAgentCursor.move({args})"
    elif action == "click":
        args = f"{json.dumps(x)}, {json.dumps(y)}, {json.dumps(label)}"
        call = f"window.__cdpAgentCursor.click({args})"
    elif action == "hide":
        call = "window.__cdpAgentCursor.hide()"
    else:
        raise ValueError(f"Unsupported cursor action: {action}")
    return f"{OVERLAY_BOOTSTRAP_JS}\n{call};"
