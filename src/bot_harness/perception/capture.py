"""Capture screenshot + accessibility tree and fuse them into an Observation.

The accessibility snapshot is the structured half of hybrid perception: it gives
the planner real element refs and text without raw DOM/CDP reads. The screenshot
is the visual half, for layout/context a tree cannot express.
"""

from __future__ import annotations

import logging

from patchright.async_api import Page

from bot_harness.perception.models import ElementRef, Observation, encode_png

log = logging.getLogger(__name__)

# Roles worth acting on or reading. Everything else is noise for the planner.
INTERESTING_ROLES = {
    "button", "link", "textbox", "searchbox", "combobox", "checkbox",
    "radio", "heading", "paragraph", "article", "listitem", "tab", "switch",
}


def _flatten_cdp_nodes(nodes: list[dict]) -> dict:
    """Convert CDP Accessibility.getFullAXTree nodes into the nested shape
    _walk expects. CDP nodes carry role/value/name and childIds; bounding
    boxes are not included (CDP AX nodes lack geometry), so boxes default
    to zero and the planner relies on the screenshot for positions.
    """
    by_id = {n.get("nodeId"): n for n in nodes}
    roots = [n for n in nodes if not n.get("ignored")]

    def convert(node: dict) -> dict:
        role = (node.get("role") or {}).get("value", "")
        name = (node.get("name") or {}).get("value", "")
        children = [convert(by_id[cid]) for cid in node.get("childIds", []) if cid in by_id]
        return {"role": role, "name": name, "children": children}

    if not roots:
        return {"role": "", "name": "", "children": []}
    # Merge multiple roots under a synthetic document node.
    return {"role": "document", "name": "", "children": [convert(r) for r in roots]}


def _walk(node: dict, out: list[ElementRef], counter: list[int]) -> None:
    role = node.get("role", "")
    name = (node.get("name") or "").strip()
    if role in INTERESTING_ROLES and name:
        box = node.get("box") or {}
        counter[0] += 1
        out.append(
            ElementRef(
                ref_id=f"e{counter[0]}",
                role=role,
                name=name[:200],
                x=float(box.get("x", 0)),
                y=float(box.get("y", 0)),
                width=float(box.get("width", 0)),
                height=float(box.get("height", 0)),
            )
        )
    for child in node.get("children", []) or []:
        _walk(child, out, counter)


async def perceive(page: Page, ax_tree: bool = False) -> Observation:
    """One perceive step: screenshot + accessibility snapshot, fused.

    The AX tree is opt-in (settings.ax_tree_enabled): it requires a CDP
    session, which is exactly the protocol-level access the stealth design
    avoids, so screenshot-only remains the default.
    """
    png = await page.screenshot(type="png", scale="css")
    tree = None
    if ax_tree:
        try:
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Accessibility.enable")
            result = await cdp.send("Accessibility.getFullAXTree")
            nodes = result.get("nodes", [])
            # Flatten the CDP AX tree into the same shape _walk expects.
            tree = _flatten_cdp_nodes(nodes)
            await cdp.detach()
        except Exception:  # noqa: BLE001 - perception must degrade, not crash the loop
            log.warning("CDP AX tree failed; continuing with screenshot only", exc_info=True)
            tree = None

    elements: list[ElementRef] = []
    if tree:
        _walk(tree, elements, [0])

    return Observation(
        url=page.url,
        title=await page.title(),
        screenshot_b64=encode_png(png),
        elements=elements,
    )
