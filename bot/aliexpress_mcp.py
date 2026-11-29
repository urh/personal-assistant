"""AliExpress tools for the personal assistant.

Search and a local cart. Checkout and payment stay with the user and household.
"""

from __future__ import annotations

import asyncio
import json

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .aliexpress import (
    AliExpressError,
    account_cart_add,
    account_login,
    cart_list,
    cart_remove,
    checkout_preview,
    place_order,
    search_products,
)

server: Server = Server("aliexpress")


def _text(payload: object) -> list[TextContent]:
    if isinstance(payload, str):
        body = payload
    else:
        body = json.dumps(payload, ensure_ascii=False)
    return [TextContent(type="text", text=body)]


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="aliexpress_search",
            description=(
                "Search AliExpress for a product type, shipped to Israel, prices "
                "in shekels on the user's logged-in account. Ignore new-user welcome "
                "prices; he is not a new user. Results are organic listings only (no sponsored "
                "placements, no affiliate links). The same item sold by many "
                "dropshippers is one group: the pick is the cheapest listing in "
                "that group, and groups with free shipping come first. "
                "cluster_orders is how many times the most popular twin sold. "
                "also is that more expensive popular twin, when it is a different "
                "listing. If the search fails, say so. Do not invent products."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Product type, in English."},
                    "limit": {"type": "integer", "description": "How many picks. Default 4."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="aliexpress_cart_add",
            description=(
                "Add one listing from aliexpress_search to the user's AliExpress cart "
                "(configured via ALIEXPRESS_EMAIL). Does not pay. Pass id, title, price_ils, "
                "url, orders, and free_shipping from the search pick. If the result "
                "says not logged in, call aliexpress_login and then try again."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "price_ils": {"type": "number"},
                    "url": {"type": "string"},
                    "orders": {"type": "integer"},
                    "free_shipping": {"type": "boolean"},
                },
                "required": ["id", "title", "price_ils", "url"],
            },
        ),
        Tool(
            name="aliexpress_cart_list",
            description="Show the assistant AliExpress cart.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="aliexpress_login",
            description=(
                "Log in to AliExpress with your configured AliExpress email. If AliExpress emails "
                "a code, it is read from that Gmail. Does not pay. Call this when "
                "a cart action says not logged in."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="aliexpress_checkout_preview",
            description=(
                "Read the AliExpress cart: items, price, and ship-to. Does not pay. "
                "Show that summary and wait for a yes before aliexpress_place_order."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="aliexpress_place_order",
            description=(
                "Pay for the current AliExpress cart with the saved address and "
                "payment. Set confirm true only after the user just said yes to "
                "the exact total from aliexpress_checkout_preview. Otherwise the "
                "call is refused."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "confirm": {"type": "boolean"},
                },
                "required": ["confirm"],
            },
        ),
        Tool(
            name="aliexpress_cart_remove",
            description="Remove one product id from the assistant AliExpress cart.",
            inputSchema={
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "required": ["id"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        if name == "aliexpress_search":
            limit = int(arguments.get("limit") or 4)
            return _text(search_products(str(arguments.get("query") or ""), limit=limit))
        if name == "aliexpress_cart_add":
            return _text(account_cart_add(arguments))
        if name == "aliexpress_login":
            return _text(account_login())
        if name == "aliexpress_checkout_preview":
            return _text(checkout_preview())
        if name == "aliexpress_place_order":
            return _text(place_order(confirm=arguments.get("confirm") is True))
        if name == "aliexpress_cart_list":
            return _text(cart_list())
        if name == "aliexpress_cart_remove":
            return _text(cart_remove(str(arguments.get("id") or "")))
    except AliExpressError as exc:
        return _text(f"AliExpress: {exc}")
    except Exception as exc:  # noqa: BLE001
        return _text(f"AliExpress failed: {type(exc).__name__}: {exc}")
    return _text(f"Unknown tool: {name}")


async def _main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
