from workspace.ui import _preview_markup


def test_player_never_embeds_preview_other_than_inspected_active():
    view = {"selected": "art_candidate", "active": "art_active", "preview_id": "art_active"}
    assert _preview_markup("demo", "proj_demo", view) == ""
    view["selected"] = "art_active"
    assert 'src="/media/demo/proj_demo/art_active"' in _preview_markup("demo", "proj_demo", view)
    view["preview_id"] = None
    assert _preview_markup("demo", "proj_demo", view) == ""


def test_player_treats_identifiers_as_url_segments_and_not_markup():
    revision = 'a/" onclick="broken'
    view = {"selected": revision, "active": revision, "preview_id": revision}
    markup = _preview_markup("demo", "test/project", view)
    assert 'src="/media/demo/test%2Fproject/a%2F%22%20onclick%3D%22broken"' in markup
    assert ' onclick=' not in markup
