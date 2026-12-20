# Owner Dashboard (portable static site)

Pure HTML/CSS/JS. No build, no backend, no database, no runtime dependency on any host.

## Serve

```bash
cd dashboard
python -m http.server 8000 --bind 127.0.0.1
```

Open `http://127.0.0.1:8000/`. For a remote host, use Tailscale or a reverse proxy with Basic Auth. Never expose the directory publicly, even though the snapshot is redacted.

## Data

Default source is `./dashboard-snapshot.json` in this same directory. Override with `?snapshot=<url>`; the URL may be relative or absolute. The file must be host-neutral: no paths, chat IDs or goal IDs from any host.

Each item carries `verified_by` (`gate` / `receipt` / `proxy`) and a baked `age_sec`. Badges are `fresh`, `aging` (>45m) and `stale` (>2h). The site never invents freshness: it displays the snapshot's own age.

## Call manager

Buttons send a fixed payload (`item_id`, `verified_by`, `age_sec`, `context`) to an adapter. `?adapter=muse|webhook` selects the adapter; endpoints live in `config.js` and can be overridden per host with `?webhook=<url>` (or `?adapter-url=<url>`). A host provides the bridge or webhook; the repository contains no host identifier.

Duplicate clicks are blocked while a request is in flight. Failures are shown in the status line and the button is re-enabled.
