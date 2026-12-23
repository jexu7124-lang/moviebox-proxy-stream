# MovieBox Online · 4K Proxy Streams — Deployment & Future Reference

Live addon: https://7cf93b4f208a-moviebox-proxy-stream.baby-beamup.club/manifest.json
Configure:  https://7cf93b4f208a-moviebox-proxy-stream.baby-beamup.club/configure

## Repositories & build
- Clean deploy repo (source of truth): `/home/user/moviebox-beamup-repo/`
- GitHub: https://github.com/jexu7124-lang/moviebox-proxy-stream (branch `main`)
- Working copy with tooling/keys: `/home/user/moviebox-proxy-addon/`
- Reusable deploy helper: `/home/user/moviebox-proxy-addon/deploy_github.py`
  (`GH_TOKEN=... python3 deploy_github.py` → verifies/creates repo, registers
  SSH pubkey, sets 4 encrypted secrets, pushes clean build without token leak)
- GitHub Actions workflow: `.github/workflows/beamup.yml`
  (`Stremio/beamup-deploy-action@v1.0.1`, force-push `HEAD:master` to Beamup)

## Credentials (saved locally, NEVER inside the clean repo)
- Classic PAT + SSH key/path/env summary: `/home/user/moviebox-proxy-addon/credentials.env` (chmod 600)
- Deploy SSH key (private): `/home/user/moviebox-proxy-addon/deploy_keys/beamup_ed25519` (chmod 600)
- Deploy SSH key (public, registered on GitHub): `.../beamup_ed25519.pub`
  `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKApi+Hyxd8oOtrqMz25wXNv7LvWTtzqt7+CuIOpco0l beamup-deploy-jexu7124-lang`
- GitHub Actions secrets: `SSH_PRIVATE_KEY`, `BEAMUP_HOST=a.baby-beamup.club`,
  `PROJECT_NAME=moviebox-proxy-stream`, `USERNAME_GITHUB=jexu7124-lang`
- Beamup SSH diagnostics: `ssh -i deploy_keys/beamup_ed25519 dokku@a.baby-beamup.club 'logs 7cf93b4f208a-moviebox-proxy-stream --tail 200'`
  (only `logs <app>` is allowed by Beamup's restricted shell)

## Host derivation
`username_hashed = sha256(lowercase(username) + "\n").hexdigest()[:12]`
→ `7cf93b4f208a` for `jexu7124-lang`; public URL `<hash>-<project>.baby-beamup.club`.

## Beamup gotchas (resolved — do not regress)
1. Manifest MUST include `"catalogs": []` — linter asserts array (`stremio-addon-linter`).
2. Do NOT commit a `Dockerfile` unless project name contains `docker`; Herokuish
   buildpack with `requirements.txt` + `Procfile` (`web: python addon.py`).
3. Beamup/nginx appends `public, max-age=...` — addon sends
   `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` +
   `X-Accel-Expires: 0` so Cloudflare BYPASSes dynamic `/stream`, `/health`.
4. Cloudflare gateway times out at ~12s; keep `MB_DEADLINE=9.0` with hard
   wall-clock deadline propagated into every proxy/network call; on timeout or
   empty answer a background thread runs `_background_fill(35s)` to warm caches.
5. `PORT` is assigned dynamically by Dokku; bind `0.0.0.0` and read `PORT`.
6. No token in `.git/config`: clean repo `origin` is `https://github.com/jexu7124-lang/moviebox-proxy-stream.git`.

## Key env vars (defaults in code)
`MB_POOL_SIZE=160`, `MB_MAX_CANDIDATES=1200`, `MB_PROBE_WORKERS=64`,
`MB_HARVEST_EVERY=10`, `MB_TOPUP_EVERY=8`, `MB_POOL_REFRESH=90`,
`MB_MIN_HEALTHY=16`, `MB_PROBE_TIMEOUT=3.5`, `MB_DEADLINE=9.0`,
`MB_FULL_BUDGET=35`, `MB_WORKERS=24`, `MB_MAX_STREAMS=250`,
`MB_TIMEZONE=Asia/Dhaka`.

## Upstream protocol
- JWT (proxy-only token): `POST https://movieboxonline.org/wefeed-h5api-bff/subject/search-suggest`
  json `{"keyword":"a","perPage":1}`, read `x-user` header → `.token`.
- Streams: `GET .../subject/play?subjectId=&se=&ep=&detailPath=<slug-after-last-dash>`
  with `Referer: https://movieboxonline.org/movies/<detailPath>`,
  `Cookie: mb_token=<jwt>`, `X-Client-Info: {"timezone":"Asia/Dhaka"}`.
  Exact detail Referer is mandatory.
- Every language/dub variant comes from `__NUXT_DATA__` on the detail page.
- Verification canary: token mint + `/subject/play` returning signed `bcdnxw` CDN links.
- Playback is CDN-direct (`cdn_direct`), never proxied.

## Tests & verification
- `python3 -m unittest -q test_addon.py` → 20 OK.
- Live Beamup (mature pool 42 healthy / 22 stream_verified):
  Dune `tt1160419` 39 streams, MobLand `tt31510819:1:1` 20 incl. 4K,
  Frisco King `tt37196475:1:1` 14; configured Hindi MobLand 7 incl. 4K.
- Local dev server: `PORT=7000 python3 addon.py` in `/home/user/moviebox-proxy-addon/`.
