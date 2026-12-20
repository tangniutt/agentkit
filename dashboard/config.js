// Portable static-site configuration. Override with ?snapshot= and ?adapter=.
// No host paths, chat IDs or goal IDs belong here.
window.DASHBOARD_CONFIG = {
  snapshotUrl: "./dashboard-snapshot.json",
  statusUrl: "./status.json",
  defaultSource: "snapshot",
  defaultAdapter: "muse",
  adapters: {
    muse: { url: "./call-manager", label: "Manager bridge" },
    webhook: { url: "", label: "Webhook" }
  }
};
