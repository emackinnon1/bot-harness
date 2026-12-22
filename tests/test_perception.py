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
