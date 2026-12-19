"""M5d.3: the UI's static tree, served and constrained. REPLAY_ONLY=1, no network.

These tests run on whatever `static/` the checked-out branch holds. On `main`
(plain engine UI) the `static/js/` module tree isn't present, so the two tests
that walk it skip; on `m7-ui` and after it merges they run for real.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
JS_DIR = STATIC / "js"

# the one allowed mention: the security-rule comment at the top of dom.js
FORBIDDEN_IN_JS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "javascript:")
DOMJS_COMMENT_LINE = 2


@pytest.fixture
def replay_client(monkeypatch):
    monkeypatch.setenv("REPLAY_ONLY", "1")
    from app import main
    return TestClient(main.app)


def _local_links(html: str) -> list[str]:
    """href/src of local stylesheets and scripts (no scheme, no //, no #)."""
    out = []
    for attr, pattern in (("href", r'<link[^>]+rel="stylesheet"[^>]+href="([^"]+)"'),
                          ("src", r'<script[^>]+src="([^"]+)"')):
        for m in re.finditer(pattern, html):
            url = m.group(1)
            if "://" in url or url.startswith("//") or url.startswith("#") or not url:
                continue
            out.append(url)
    return out


def test_get_serves_index_and_every_local_asset_it_links(replay_client):
    r = replay_client.get("/")
    assert r.status_code == 200 and "<!doctype html" in r.text.lower()
    links = _local_links(r.text)
    assert links, "index.html links no local stylesheet or script"
    for url in links:
        assert replay_client.get(url).status_code == 200, url


@pytest.mark.skipif(not JS_DIR.is_dir(), reason="the m7-ui static/js module tree isn't on this branch yet")
def test_every_relative_js_import_is_served(replay_client):
    imports = set()
    for f in sorted(JS_DIR.glob("*.js")):
        for m in re.finditer(r'(?:from|import)\s+["\'](\.[^"\']+)["\']', f.read_text()):
            imports.add((f.name, m.group(1)))
    assert imports, "static/js has no relative imports to check"
    for src, rel in imports:
        url = f"/js/{(Path(src).parent / rel).as_posix()}"
        assert replay_client.get(url).status_code == 200, (src, rel)


@pytest.mark.skipif(not JS_DIR.is_dir(), reason="the m7-ui static/js module tree isn't on this branch yet")
def test_no_innerhtml_eval_or_javascript_urls_in_static_js():
    for f in sorted(JS_DIR.glob("*.js")):
        for lineno, line in enumerate(f.read_text().splitlines(), start=1):
            for bad in FORBIDDEN_IN_JS:
                if bad in line:
                    # the single allowed mention: the security-rule comment in dom.js
                    assert (f.name == "dom.js" and lineno == DOMJS_COMMENT_LINE and bad == "innerHTML"), \
                        (f.name, lineno, bad, line.strip()[:80])


def test_static_never_hardcodes_the_product_name(replay_client):
    # static/docs is documentation, like the README: it names the product on purpose
    files = [p for p in STATIC.rglob("*") if p.is_file() and STATIC / "docs" not in p.parents]
    assert files
    for p in files:
        assert config.PRODUCT_NAME not in p.read_text(errors="ignore"), p.relative_to(STATIC)
    # it comes from /health instead
    health = replay_client.get("/health").json()
    assert health["product"] == config.PRODUCT_NAME and health["product"]
