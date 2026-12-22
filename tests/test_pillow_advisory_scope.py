from pathlib import Path


def test_freefall_does_not_use_pillow_imagemath_while_advisory_is_unfixed():
    source = Path(__file__).parents[1] / "src" / "freefall"
    files = list(source.rglob("*.py"))
    assert files
    assert all("ImageMath" not in path.read_text(encoding="utf-8") for path in files)
