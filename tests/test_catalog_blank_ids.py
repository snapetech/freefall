"""A blank model id in a vendor answer survives parse(), lands in the cache, then
fails the cache reader's stricter strip() check — invalidating the whole cached
catalog on the next read."""

from freefall import catalog


def test_parse_drops_blank_ids_like_the_cache_reader_does():
    body = {
        "data": [
            {"id": "valid-model", "name": "V", "vision": True, "tools": False, "context": 8},
            {"id": "   ", "name": "Blank", "vision": False, "tools": False, "context": 4},
        ]
    }
    models = catalog.parse("openrouter", body)
    assert [m.id for m in models] == ["valid-model"]


def test_blank_id_does_not_reach_cache_rows(tmp_path):
    body = {
        "data": [
            {"id": "keep", "name": "K", "vision": True, "tools": True, "context": 128},
            {"id": "", "name": "Empty", "vision": False, "tools": False, "context": 0},
        ]
    }
    models = catalog.parse("openrouter", body)
    rows = [{"id": m.id, "name": m.name, "vision": m.vision, "tools": m.tools, "context": m.context} for m in models]
    assert all(catalog._valid_cached_model(row) for row in rows)
