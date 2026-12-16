"""The SPA catch-all must never serve a file from outside the static directory."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.main import mount_spa


@pytest.fixture
async def spa(tmp_path):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("INDEX")
    (static / "favicon.svg").write_text("ICON")
    (static / "assets" / "app.js").write_text("JS")
    (tmp_path / "secret.txt").write_text("SECRET")
    # shares the static directory's name as a prefix, so a string comparison would pass it
    (tmp_path / "static-private").mkdir()
    (tmp_path / "static-private" / "secret.txt").write_text("SECRET")
    (static / "link.txt").symlink_to(tmp_path / "secret.txt")
    app = FastAPI()
    mount_spa(app, str(static))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, tmp_path


async def test_serves_real_files_and_falls_back_to_index(spa):
    client, _ = spa
    assert (await client.get("/favicon.svg")).text == "ICON"
    assert (await client.get("/assets/app.js")).text == "JS"
    assert (await client.get("/")).text == "INDEX"
    assert (await client.get("/scenarios/123")).text == "INDEX"


@pytest.mark.parametrize(
    "path",
    [
        "/{root}/secret.txt",
        "/%2F{root}/secret.txt",
        "/%2e%2e/secret.txt",
        "/..%2Fsecret.txt",
        "/assets/%2e%2e/%2e%2e/secret.txt",
        "/..%2Fstatic-private/secret.txt",
        "/link.txt",
        "//etc/passwd",
        "//proc/self/status",
    ],
)
async def test_never_serves_files_outside_the_static_directory(spa, path):
    client, tmp_path = spa
    url = path.replace("{root}", str(tmp_path) if "%2F{" not in path else str(tmp_path)[1:])
    response = await client.get(f"http://test{url}")
    # the /assets mount answers 404 itself; the catch-all answers with the SPA
    assert response.status_code == 404 or response.text == "INDEX"


async def test_unservable_names_fall_back_to_index(spa):
    client, _ = spa
    assert (await client.get("/a%00b")).text == "INDEX"
    assert (await client.get("/" + "a" * 5000)).text == "INDEX"
