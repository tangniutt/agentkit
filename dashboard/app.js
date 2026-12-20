(function (scope) {
  "use strict";
  var CFG = scope.DASHBOARD_CONFIG || { snapshotUrl: "./dashboard-snapshot.json", defaultAdapter: "muse", adapters: {} };
  var search = scope.location && scope.location.search ? scope.location.search : "";
  var params = new URLSearchParams(search);

  function source() { return params.get("source") || CFG.defaultSource || "snapshot"; }
  function snapshotUrl() { return params.get("snapshot") || CFG.snapshotUrl; }
  function dataUrl() {
    return source() === "status"
      ? (params.get("status") || CFG.statusUrl || "./status.json")
      : snapshotUrl();
  }
  function adapterName() { return params.get("adapter") || CFG.defaultAdapter || "muse"; }
  function adapterUrl() {
    var adapter = CFG.adapters && CFG.adapters[adapterName()];
    return params.get("webhook") || params.get("adapter-url") || (adapter && adapter.url);
  }
  function humanAge(sec) {
    var n = Math.max(0, Number(sec) || 0);
    if (n < 60) return n + "s";
    if (n < 3600) return Math.floor(n / 60) + "m";
    return Math.floor(n / 3600) + "h" + Math.floor((n % 3600) / 60) + "m";
  }
  // Fixed payload: an adapter never receives host paths, chat IDs or goal IDs.
  function payloadFor(item) {
    return {
      item_id: String(item.item_id || ""),
      verified_by: String(item.verified_by || ""),
      age_sec: Number(item.age_sec || 0),
      context: String(item.context || "").slice(0, 240)
    };
  }
  function badgeClass(item) { return "badge-" + (item.staleness || "fresh"); }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function itemNode(item, withButton) {
    var li = el("li", "item");
    var top = el("div", "item-top");
    top.appendChild(el("span", "item-title", item.title || item.item_id));
    top.appendChild(el("span", "badge " + badgeClass(item), item.verified_by + " · " + humanAge(item.age_sec)));
    li.appendChild(top);
    if (item.item_id) li.appendChild(el("p", "item-id", item.item_id));
    if (item.stale_reason) li.appendChild(el("p", "stale-note", "stale: " + item.stale_reason));
    if (item.context) li.appendChild(el("p", "context", item.context));
    if (withButton) {
      var button = el("button", "call-manager", "叫主管");
      button.type = "button";
      button.setAttribute("data-item-id", item.item_id);
      button.addEventListener("click", function () { callManager(item, button); });
      li.appendChild(button);
    }
    return li;
  }

  function render(snapshot) {
    var meta = document.getElementById("meta");
    var needs = document.getElementById("needs");
    var landed = document.getElementById("landed");
    meta.textContent = "生成于 " + (snapshot.generated_at || "unknown") + " · 来源 " + (snapshot.source || "unknown") +
      " · 数据年龄以快照为准";
    needs.textContent = "";
    (snapshot.needs_you || []).forEach(function (item) { needs.appendChild(itemNode(item, true)); });
    landed.textContent = "";
    (snapshot.landed || []).forEach(function (item) { landed.appendChild(itemNode(item, false)); });
  }

  async function callManager(item, button) {
    if (!button || button.disabled) return;
    var status = document.getElementById("status");
    var name = adapterName();
    var url = adapterUrl();
    if (!url) {
      status.textContent = "适配器未配置：" + name;
      return;
    }
    button.disabled = true;
    status.textContent = "正在送达 " + name + "…";
    try {
      var response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payloadFor(item))
      });
      if (!response.ok) throw new Error("HTTP " + response.status);
      status.textContent = "已送达：" + item.item_id + " · " + name;
    } catch (err) {
      button.disabled = false;
      status.textContent = "送达失败：" + (err && err.message ? err.message : String(err));
    }
  }

  async function load() {
    var status = document.getElementById("status");
    try {
      var response = await fetch(dataUrl(), { cache: "no-store" });
      if (!response.ok) throw new Error("HTTP " + response.status);
      var snapshot = await response.json();
      render(snapshot);
      status.textContent = "";
    } catch (err) {
      status.textContent = "快照读取失败：" + (err && err.message ? err.message : String(err));
    }
  }

  var Dashboard = { payloadFor: payloadFor, badgeClass: badgeClass, render: render, load: load,
                    callManager: callManager, source: source, snapshotUrl: snapshotUrl, dataUrl: dataUrl, adapterName: adapterName,
                    adapterUrl: adapterUrl, humanAge: humanAge };
  scope.Dashboard = Dashboard;
  if (typeof module !== "undefined" && module.exports) module.exports = Dashboard;
  if (typeof document !== "undefined") load();
})(typeof window !== "undefined" ? window : globalThis);
