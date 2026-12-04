// CDP Agent Tab Groups - Manifest V3 Service Worker
// Invoked directly by cdp.py via CDP Runtime.evaluate on this Service Worker target.

const VALID_COLORS = new Set([
  "grey",
  "blue",
  "red",
  "yellow",
  "green",
  "pink",
  "purple",
  "cyan",
  "orange"
]);

function normalizeColor(color) {
  if (typeof color === "string" && VALID_COLORS.has(color.toLowerCase())) {
    return color.toLowerCase();
  }
  return "blue";
}

async function findMatchingTab({ url, title }) {
  const tabs = await chrome.tabs.query({});
  const urlNorm = (url || "").trim().toLowerCase();
  const titleNorm = (title || "").trim().toLowerCase();

  // 1. Exact URL match (prefer active tab)
  if (urlNorm) {
    const exact = tabs.filter((t) => (t.url || "").toLowerCase() === urlNorm);
    if (exact.length) {
      return exact.find((t) => t.active) || exact[exact.length - 1];
    }
  }

  // 2. URL substring match
  if (urlNorm) {
    const partial = tabs.filter((t) => (t.url || "").toLowerCase().includes(urlNorm));
    if (partial.length) {
      return partial.find((t) => t.active) || partial[partial.length - 1];
    }
  }

  // 3. Title substring match
  if (titleNorm) {
    const byTitle = tabs.filter((t) => (t.title || "").toLowerCase().includes(titleNorm));
    if (byTitle.length) {
      return byTitle.find((t) => t.active) || byTitle[byTitle.length - 1];
    }
  }

  return null;
}

globalThis.__cdpTabGroups = {
  version: "1.0.0",

  async groupTab({ url = "", title = "", groupTitle = "Agente", color = "blue" } = {}) {
    const tab = await findMatchingTab({ url, title });
    if (!tab || typeof tab.id !== "number") {
      return { ok: false, error: "Matching tab not found", url, title };
    }

    const cleanTitle = (groupTitle || "Agente").trim();
    const cleanColor = normalizeColor(color);

    const existingGroups = await chrome.tabGroups.query({
      windowId: tab.windowId,
      title: cleanTitle
    });

    let groupId;
    if (existingGroups.length > 0) {
      groupId = await chrome.tabs.group({
        groupId: existingGroups[0].id,
        tabIds: [tab.id]
      });
      if (color) {
        await chrome.tabGroups.update(groupId, { title: cleanTitle, color: cleanColor });
      }
    } else {
      groupId = await chrome.tabs.group({
        createProperties: { windowId: tab.windowId },
        tabIds: [tab.id]
      });
      await chrome.tabGroups.update(groupId, {
        title: cleanTitle,
        color: cleanColor,
        collapsed: false
      });
    }

    return {
      ok: true,
      tabId: tab.id,
      windowId: tab.windowId,
      groupId,
      title: cleanTitle,
      color: cleanColor
    };
  },

  async ungroupTab({ url = "", title = "" } = {}) {
    const tab = await findMatchingTab({ url, title });
    if (!tab || typeof tab.id !== "number") {
      return { ok: false, error: "Matching tab not found", url, title };
    }
    if (tab.groupId === chrome.tabGroups.TAB_GROUP_ID_NONE) {
      return { ok: true, tabId: tab.id, alreadyUngrouped: true };
    }
    await chrome.tabs.ungroup([tab.id]);
    return { ok: true, tabId: tab.id, ungrouped: true };
  },

  async listGroups() {
    const groups = await chrome.tabGroups.query({});
    const tabs = await chrome.tabs.query({});
    return groups.map((g) => ({
      id: g.id,
      windowId: g.windowId,
      title: g.title || "",
      color: g.color,
      collapsed: g.collapsed,
      tabs: tabs
        .filter((t) => t.groupId === g.id)
        .map((t) => ({ id: t.id, title: t.title || "", url: t.url || "" }))
    }));
  },

  async renameGroup({ currentTitle, newTitle, color } = {}) {
    const groups = await chrome.tabGroups.query({ title: currentTitle });
    if (!groups.length) {
      return { ok: false, error: `Group '${currentTitle}' not found` };
    }
    const updateProps = {};
    if (newTitle) updateProps.title = newTitle.trim();
    if (color) updateProps.color = normalizeColor(color);
    const updated = await chrome.tabGroups.update(groups[0].id, updateProps);
    return { ok: true, id: updated.id, title: updated.title, color: updated.color };
  }
};

// Lightweight listeners ensure Chrome wakes this MV3 Service Worker whenever cdp.py creates or activates a tab.
chrome.runtime.onInstalled.addListener(() => {});
chrome.tabs.onCreated.addListener(() => {});
chrome.tabs.onActivated.addListener(() => {});
