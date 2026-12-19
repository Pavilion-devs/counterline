"""/docs is the product's own page; FastAPI's interactive API page lives at /api/docs."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

STATIC = Path(__file__).resolve().parent.parent / "static"


def test_docs_route_serves_our_page_and_api_docs_moved():
    c = TestClient(app)
    r = c.get("/docs")
    assert r.status_code == 200 and "Set up Counterline" in r.text
    assert "swagger" in c.get("/api/docs").text.lower()


def test_docs_page_links_resolve():
    html = (STATIC / "docs" / "index.html").read_text()
    ids = set(re.findall(r'id="([^"]+)"', html))
    for anchor in re.findall(r'href="#([^"]+)"', html):
        assert anchor in ids, anchor
    c = TestClient(app)
    for url in set(re.findall(r'(?:href|src)="(/[^"#]*)(?:#[^"]*)?"', html)):
        assert c.get(url).status_code == 200, url
