from types import SimpleNamespace

from fastapi.testclient import TestClient

from workspace.app import create_media_app


def test_preview_is_resolved_for_every_range_request(tmp_path):
    preview = tmp_path / "sample.mp4"
    preview.write_bytes(b"abcdefghij")
    calls = []
    eligible = True

    def resolve(project_id, artifact_id):
        calls.append((project_id, artifact_id))
        if not eligible:
            raise ValueError("approval was revoked")
        return preview

    stores = SimpleNamespace(get=lambda _: SimpleNamespace(resolve_preview=resolve))
    client = TestClient(create_media_app(stores), base_url="http://localhost")
    url = "/media/demo/proj_example/art_example"
    response = client.get(url, headers={"Range": "bytes=2-4"})
    assert response.status_code == 206
    assert response.content == b"cde"
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["cache-control"] == "no-store"

    eligible = False
    denied = client.get(url, headers={"Range": "bytes=5-7"})
    assert denied.status_code == 404
    assert "approval was revoked" not in denied.text
    assert denied.headers["cache-control"] == "no-store"
    assert calls == [("proj_example", "art_example")] * 2


def test_media_route_rejects_ambiguous_store_and_host():
    def unexpected(_):
        raise AssertionError("invalid request reached the stores")

    app = create_media_app(SimpleNamespace(get=unexpected))
    assert TestClient(app, base_url="http://localhost").get(
        "/media/other/proj_example/art_example"
    ).status_code == 404
    assert TestClient(app, base_url="http://untrusted.test").get(
        "/media/demo/proj_example/art_example"
    ).status_code == 400
