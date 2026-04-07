# SWE-Next Project Page

This folder contains the project website, hosted via [GitHub Pages](https://tiger-ai-lab.github.io/SWE-Next/).

## Local Preview

```bash
cd docs
python -m http.server 8080
# Open http://localhost:8080
```

## GitHub Pages Setup

1. Go to **Settings → Pages** in the GitHub repository.
2. Set **Source** to `Deploy from a branch`.
3. Set **Branch** to `jiarong` (or `main`) and folder to `/docs`.
4. Save — the site will be live at `https://tiger-ai-lab.github.io/SWE-Next/`.

## Customization

- `index.html` — main project page content.
- `static/css/index.css` — custom styles (Bulma framework is pre-included).
- `static/js/index.js` — page logic (carousel, slider).
- `static/images/` — place figures and diagrams here.

Built from the [Nerfies project page template](https://github.com/nerfies/nerfies.github.io).
