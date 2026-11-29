"""iHerb tools for the personal assistant.

Search only. Login and payment stay in the user's browser, on iherb.com.
"""

from __future__ import annotations

import asyncio
import json

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .iherb import IHerbError, product_details, search_products

server: Server = Server("iherb")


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
            name="iherb_search",
            description=(
                "Search iHerb Israel (il.iherb.com) for a product. Prices are in "
                "shekels. The request goes only to iHerb. No login and no payment. "
                "If a product is out of stock, say so. Do not invent products."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Product, in English."},
                    "limit": {"type": "integer", "description": "How many results. Default 8."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="iherb_product",
            description=(
                "Read one il.iherb.com product page: price, stock, active ingredient. "
                "Does not add to cart and does not pay. Give the user the URL to buy it."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "An https://il.iherb.com/pr/ URL."},
                },
                "required": ["url"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    try:
        if name == "iherb_search":
            limit = int(arguments.get("limit") or 8)
            return _text(search_products(str(arguments.get("query") or ""), limit=limit))
        if name == "iherb_product":
            return _text(product_details(str(arguments.get("url") or "")))
    except IHerbError as exc:
        return _text(f"iHerb: {exc}")
    except Exception as exc:  # noqa: BLE001
        return _text(f"iHerb failed: {type(exc).__name__}: {exc}")
    return _text(f"Unknown tool: {name}")


async def _main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
