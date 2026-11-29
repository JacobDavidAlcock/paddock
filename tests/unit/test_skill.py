from importlib import resources


def _frontmatter(text: str) -> str:
    assert text.startswith("---\n")
    end = text.find("\n---\n", 4)
    assert end != -1
    return text[4:end]


def test_packaged_skill_frontmatter_is_valid_simple_yaml():
    text = resources.files("paddock").joinpath("SKILL.md").read_text()
    metadata = {}

    for line in _frontmatter(text).splitlines():
        key, separator, value = line.partition(":")
        assert separator == ":", line
        assert key in {"name", "description"}
        assert key.strip() == key
        value = value.strip()
        assert value, key

        if value[0] in {"'", '"'}:
            assert value[-1] == value[0], line
            parsed = value[1:-1]
        else:
            parsed = value
            assert ": " not in parsed, line

        metadata[key] = parsed

    assert metadata == {
        "name": "paddock",
        "description": "Drive the user's real Chrome, logged in as them, over CDP: click, type, navigate, read JS-rendered or logged-in pages. Many agents can use it at once. Not for plain HTTP fetches of public content - use curl for those.",
    }


def test_every_copy_of_the_skill_is_the_same():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    packaged = (root / "src/paddock/SKILL.md").read_text(encoding="utf-8")
    assert (root / "SKILL.md").read_text(encoding="utf-8") == packaged
    assert (root / "skills/paddock/SKILL.md").read_text(encoding="utf-8") == packaged


def test_the_skill_stays_short():
    text = resources.files("paddock").joinpath("SKILL.md").read_text(encoding="utf-8")
    assert len(text) < 5000  # loaded into every agent that uses paddock: every word costs tokens on every task
