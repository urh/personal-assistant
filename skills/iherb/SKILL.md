---
description: Search iHerb Israel for a product. Use when User or Partner mention iHerb, אייהרב, or a supplement or shampoo they want from there.
---

# iHerb

Ship to Israel. Prices in shekels. The tools are on the `iherb` server. Call `mcp_call` with `server` `iherb`. `mcp_call` starts that server.

The server requests only `https://il.iherb.com`. It does not take a password, does not log in, and does not pay.

## Search

Call `iherb_search` with a short English query. For one product page, call `iherb_product` with the `url` from the search.

Reply with the title, the price in shekels, whether it is in stock, and the link. If `in_stock` is false, say the stock note and do not pretend it can be ordered today.

## Buying

Do not ask for a password or a Google code. Send the product link. User signs in on that page himself, with Google if he wants, and pays there. Do not place the order from here.
