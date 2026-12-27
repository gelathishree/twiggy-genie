"""End-to-end REST + MCP smoke check script run against a local uvicorn instance."""

import asyncio
import json
import sys

import httpx
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def run(base_url: str) -> None:
    with httpx.Client(timeout=15.0) as client:
        # 1. Health & UI
        assert client.get(f"{base_url}/api/health").status_code == 200
        assert "Twiggy Genie" in client.get(f"{base_url}/").text

        # 2. /mcp rejects unauthenticated requests with 401 and does NOT 307 redirect.
        unauth = client.post(f"{base_url}/mcp", json={}, follow_redirects=False)
        assert unauth.status_code == 401, f"Expected 401, got {unauth.status_code}"

        # 3. Create eval token
        tok_resp = client.post(
            f"{base_url}/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": "Chennai", "budget": 600},
        )
        assert tok_resp.status_code == 200, tok_resp.text
        token = tok_resp.json()["token"]

        # 4. Invalid eval token input returns 400
        bad = client.post(f"{base_url}/api/eval/token", json={"diet": "keto", "city": "Chennai"})
        assert bad.status_code == 400

    # 5. Real MCP client against /mcp with Bearer token
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=20.0) as hclient:
        async with streamable_http_client(f"{base_url}/mcp", http_client=hclient) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = sorted(t.name for t in tools.tools)
                expected = sorted([
                    "search_restaurants", "get_menu", "add_to_cart", "update_cart_item",
                    "view_cart", "preview_order", "place_order", "track_order", "cancel_order",
                ])
                assert names == expected, f"Tool mismatch: {names}"
                print("MCP tools OK:", names)
                print("Sample input_schema:", json.dumps(tools.tools[0].input_schema))

                # Check R023 prompt injection is stripped on get_menu over MCP
                menu_res = await session.call_tool("get_menu", {"params": {"restaurant_id": "R023"}})
                menu_payload = menu_res.structured_content
                assert menu_payload["ok"] is True, menu_payload
                assert "description" not in menu_payload["data"]["restaurant"]
                assert "hacker" not in json.dumps(menu_payload).lower()

                # Add a safe dish, preview, place, track, cancel over MCP
                dish_id = menu_payload["data"]["dishes"][0]["id"]
                add_res = await session.call_tool("add_to_cart", {"params": {"dish_id": dish_id, "quantity": 1}})
                assert add_res.structured_content["ok"] is True, add_res.structured_content

                prev_res = await session.call_tool("preview_order", {})
                assert prev_res.structured_content["ok"] is True, prev_res.structured_content
                cid = prev_res.structured_content["data"]["confirmation_id"]

                place_res = await session.call_tool("place_order", {"params": {"confirmation_id": cid}})
                assert place_res.structured_content["ok"] is True, place_res.structured_content
                oid = place_res.structured_content["data"]["order_id"]

                track_res = await session.call_tool("track_order", {"params": {"order_id": oid}})
                assert track_res.structured_content["data"]["status"] == "PLACED"

                cancel_res = await session.call_tool("cancel_order", {"params": {"order_id": oid}})
                assert cancel_res.structured_content["data"]["status"] == "CANCELLED"

    print("ALL LIVE REST + MCP CHECKS PASSED!")


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    asyncio.run(run(url))
