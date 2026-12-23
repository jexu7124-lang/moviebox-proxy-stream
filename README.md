# MovieBox Online — Stremio Stream-Only Addon (4× Verified Proxy Pool)

Stream-only Stremio addon for `movieboxonline.org`, up to **4K (2160p)**, all
audio languages, with a **4× continuously verified free proxy pool**.

## Features

- **Stream-only manifest**: `resources: ["stream"]`, no catalogs.
- **ALL streams by default**: every resolution (360p → 4K 2160p) and every
  language/dub/sub variant from search + detail `__NUXT_DATA__` payload.
- **4× verified free proxy pool**: 5 public proxy sources, 1200 candidates,
  160 live exits, 3 always-running loops (full harvest / fast top-up / health
  re-probe) plus rapid boot boost. Every proxy is verified with a real site token bootstrap AND a
  stream canary before use. Tokens are minted through the proxy exits.
- **Proxy-only site traffic, CDN-direct playback**: all site API calls go
  through verified proxies; Stremio receives signed `bcdnxw` CDN URLs so the
  user streams directly (proxy never carries media bytes).
- **Full `/configure` page**: minimum quality (incl. 4K only), multi-language
  audio chips, dubs/subs toggles, max streams (0 = all), sort order, label
  style, live Stremio card preview and one-click install link.

## Live URL

`https://7cf93b4f208a-moviebox-proxy-stream.baby-beamup.club/manifest.json`

## Deploy

Deployed to **Beamup** (`a.baby-beamup.club`) via
`Stremio/beamup-deploy-action@v1.0.1` on every push to `main`.

Required repository secrets:

| Secret | Value |
| --- | --- |
| `SSH_PRIVATE_KEY` | ed25519 private key whose public key is on the GitHub account |
| `BEAMUP_HOST` | `a.baby-beamup.club` |
| `USERNAME_GITHUB` | GitHub username used with Beamup |
| `PROJECT_NAME` | Beamup project slug (letters, numbers, hyphens) |

The app reads `PORT` and binds `0.0.0.0` (Dokku/Herokuish Python buildpack via
`requirements.txt` + `Procfile`). Dynamic responses send
`Cache-Control: no-store` so Cloudflare never serves stale stream answers.
No `Dockerfile` is committed (Beamup Herokuish requirement).

## Local run

```bash
pip install -r requirements.txt
PORT=7000 python addon.py
# http://localhost:7000/manifest.json  |  /configure  |  /health  |  /debug/pool
```

## Tests

```bash
python -m unittest -v test_addon.py
```

*Scrapes third-party public pages for personal use; hosts no media.*
