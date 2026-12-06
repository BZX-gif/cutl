# CUTLY Website (Vercel)

This directory is the **static marketing/download website** for CUTLY. It is a
separate product from the desktop application:

| Product | Where it lives | How it's distributed |
|---|---|---|
| CUTLY Desktop (PySide6 app) | repo root (`cutly/`, `cutly_launcher.py`) | Windows executable via **GitHub Releases**; macOS/Linux from source |
| CUTLY Website (this folder) | `website/` (plain HTML/CSS) | **Vercel** static deployment |

> **The desktop app cannot be deployed on Vercel.** It is a PySide6 GUI +
> FFmpeg subprocess application with no HTTP server. Vercel's
> `[PYTHON_ENTRYPOINT_NOT_FOUND]` error means it mistook the repo for a Python
> web app (because of `pyproject.toml`) and looked for a web entrypoint that
> does not — and should not — exist. Do not add a fake Flask/FastAPI server to
> satisfy it; configure Vercel for this static site instead (below).

## Vercel configuration

No build step, no framework, no dependencies — just static files.

**Option A — Root Directory = repository root (default).**
The repo-root `vercel.json` already sets `"framework": null`,
`"buildCommand": null`, `"installCommand": null`, and
`"outputDirectory": "website"`, so Vercel serves this folder and never invokes
the Python builder.

**Option B — Root Directory = `website`.**
Set the project's Root Directory to `website` in the Vercel dashboard
(Project Settings → Root Directory). `website/vercel.json` then applies
(framework: null, output = this folder).

Either way: **Framework Preset = Other / None**. Do not select a Python
preset. There is no server code to deploy.

Preview locally (optional):

```bash
python3 -m http.server 8000 --directory website
# open http://localhost:8000
```

## Download links

The site's download buttons link to
<https://github.com/BZX-gif/cutl/releases> — the canonical place where Windows
builds are published. **No GitHub Release exists yet**; to publish the first
one (on Windows):

```bat
build_windows.bat
gh release create v0.1.0 dist\CUTLY --title "CUTLY v0.1.0" --notes "First release"
```

(Adjust the asset path/notes as needed; see the root README's *Packaging*
section.) Until a release is published, the Releases page shows GitHub's
"no releases yet" state — the links are correct, there is simply nothing to
download yet.

## Files

- `index.html` — landing page (features, how-it-works, download links)
- `styles.css` — dark theme matching the desktop app; no external assets/fonts
- `vercel.json` — static deployment settings for Root Directory = `website`
