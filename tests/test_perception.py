import pytest

from bot_harness.perception.capture import _walk
from bot_harness.perception.models import Observation


def test_walk_extracts_interesting_named_elements():
    tree = {
        "role": "document",
        "children": [
            {
                "role": "button", "name": "Comment",
                "box": {"x": 10, "y": 20, "width": 80, "height": 30},
            },
            {"role": "generic", "name": "", "children": [
                {
                    "role": "link", "name": "Home",
                    "box": {"x": 0, "y": 0, "width": 40, "height": 20},
                },
            ]},
            {"role": "button", "name": ""},  # unnamed -> skipped
        ],
    }
    out = []
    _walk(tree, out, [0])
    assert [(e.ref_id, e.role, e.name) for e in out] == [
        ("e1", "button", "Comment"),
        ("e2", "link", "Home"),
    ]
    assert out[0].center == (50.0, 35.0)


def test_observation_lookup_and_text():
    obs = Observation(url="https://example.com", title="T", screenshot_b64="abc")
    assert obs.element_by_ref("e1") is None
    assert "URL: https://example.com" in obs.to_text()


@pytest.mark.asyncio
async def test_screenshot_only_perception_uses_css_pixels_without_cdp():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from bot_harness.perception.capture import perceive

    cdp = AsyncMock()
    page = SimpleNamespace(
        url="https://example.com/", screenshot=AsyncMock(return_value=b"png"),
        title=AsyncMock(return_value="Example"),
        context=SimpleNamespace(new_cdp_session=cdp),
    )

    observation = await perceive(page)

    assert observation.screenshot_b64 == "cG5n" and observation.elements == []
    page.screenshot.assert_awaited_once_with(type="png", scale="css")
    cdp.assert_not_awaited()
