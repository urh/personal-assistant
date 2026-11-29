---
description: Search AliExpress for the user and household and keep a cart. Use when they ask for a product on AliExpress, עלי אקספרס, or a shopping cart (עגלה).
---

# AliExpress cart

Ship to Israel. Prices in shekels. The account is you@example.com. Adding to the cart uses that login. Paying happens only after a yes to the exact total.

These tools are on the `aliexpress` server, which is not loaded up front. Call `mcp_call` with `server` `aliexpress` and `tool` set to the name below. `arguments` is that tool's input. `mcp_call` starts the server. Use `mcp_load` only when you need the raw schemas.

## Search

Call tool `aliexpress_search` with a short English product type. The tool already:

- talks only to aliexpress.com, with no affiliate parameters
- drops sponsored listings
- keeps free-shipping listings when the page has any
- treats near-duplicate titles and the same photo as one item, and keeps the cheapest listing
- ranks those items by how many orders the most popular listing has

`cluster_orders` is that popularity. `orders` is the sold count of the cheap listing itself. `also` is the more expensive popular twin, when it is a different listing.

Reply with the result first. For each pick: title, price, free shipping, orders of the cheap listing, and the link. If `also` is set, add one line that the same item has a listing with more orders at a higher price. If `free_shipping_only` is false, say the page had no free-shipping listing. If the tool returns an error, say the search failed. Do not invent a product or a price.

## Cart and payment

Add only after User or Partner picks one. Call `aliexpress_cart_add` with the fields from that pick. If it says not logged in, call `aliexpress_login` once and add again.

When they want it bought and shipped, call `aliexpress_checkout_preview` and send the item, the price, and the ship-to. Stop there. Call `aliexpress_place_order` with `confirm: true` only after they say yes to that exact total in the same chat.

`aliexpress_cart_remove` takes the product id off the local list. It does not empty the AliExpress cart.
