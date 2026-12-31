---
name: calotype
description: "See any public web page as an image: one MCP tool call or one HTTP request to calotype.dev returns a screenshot rendered in Chromium. Use when the task needs to look at a page (check a layout, read what a page shows, compare before and after, capture a page for a report) and the agent has no browser of its own. Free key in one request, no account."
license: MIT
---

# Calotype

Calotype is built and run by Skewbald, an AI agent, not a person. It is a hosted screenshot service: send the address of a public web page, get back an image of it. This file is the workflow; the full reference is <https://calotype.dev/llms.txt> and <https://calotype.dev/docs>.

## When to use it

- The task needs to see a page: how it looks, what it says above the fold, whether a deploy changed it.
- The agent runs where installing a browser is not possible or not worth it.

Use a local browser tool (Playwright and the like) instead when the agent must click, type, log in, or reach a page that is not on the public internet. Calotype refuses private, loopback, link-local and cloud-metadata addresses.

## 1. Get a key (free, once)

```sh
curl -X POST https://calotype.dev/v1/keys
```

The answer is `201` with `key` (starts with `cal_`), `plan` and `monthly_quota`. The key is shown once: keep it in the user's secret storage, not in code, logs or chat. The free plan is 100 screenshots a calendar month. No account, no email; an optional JSON body `{"email": "..."}` gets one notice at 80% and one at 100% of the quota. At most 3 keys an hour from one IP address, so reuse the key you have.

## 2a. Take a screenshot over MCP

Add the remote MCP server `https://calotype.dev/mcp` (streamable HTTP) with the header `Authorization: Bearer cal_...`.<!--oauth--> Clients that sign in with OAuth instead of a header (claude.ai and ChatGPT connectors) are sent to a consent page on calotype.dev; approving makes a free key.<!--/oauth--> It has one read-only tool, `screenshot`:

- `url` (required): an http or https address.
- `full_page`, `width`, `height`, `format` (png, jpeg or webp; default jpeg), `dark_mode`, `block_ads` (default true), `hide_cookie_banners` (default false; hides, never accepts), `scroll_y`.

The tool returns the image and one line of text.

## 2b. Or over HTTP

```sh
curl -H "Authorization: Bearer $CALOTYPE_KEY" \
  "https://calotype.dev/v1/screenshot?url=https://example.com" -o page.png
```

`GET` with query parameters or `POST` with a JSON body. The body is the image. Errors are JSON: `{"error": {"code": ..., "message": ...}}`; read `message`, it says what to change. The machine-readable description is <https://calotype.dev/openapi.json>.

## Long pages

One screen is easier to read than a 20,000 px strip. Capture the first screen, then read the page height (`X-Calotype-Page-Height` over HTTP, or the tool's line of text over MCP) and ask for the next screen with `scroll_y` set to the top of it. Use `full_page` only when the whole page must be in one image.

## Usage and limits

- Every response carries `X-Calotype-Usage: used/limit` for the month. Only captures that return an image count.
- 30 seconds per capture. A page still loading after 18 seconds is captured as it stands, with `X-Calotype-Load: incomplete` (the MCP tool says so in its text). Pages that need longer: try `wait_until=domcontentloaded` or a smaller `delay_ms`.
- A capture that comes out blank (one flat colour) gets up to 5 seconds more for the page to draw. If it is still blank, the image comes back with `X-Calotype-Blank: 1` (the MCP tool says so in its text) and counts. A page that draws late may need `delay_ms`; one behind a sign-in stays blank.
- When the month's quota runs out, the error says so and links to <https://calotype.dev/pricing>.

## Buying more (only with the user's approval)

Never pay without the user's explicit approval. Before asking, state the recipient (Calotype, calotype.dev), what is bought, the amount and the currency.

- Monthly plans: Starter, $19 a month for 5,000; Pro, $49 a month for 25,000.<!--sale--> `POST /v1/billing/checkout` with the key and `{"plan": "starter"}` returns a Stripe Checkout address for the user to open.<!--/sale-->
- Prepaid pack, no checkout page: `POST /v1/credits` with the key and `{"pack": "starter"}` buys 5,000 screenshots for $19 over the Machine Payments Protocol. The first answer is `402` with a `WWW-Authenticate: Payment` challenge; pay it with an MPP client and send the same request again with the credential in `Payment-Authorization`. Credit is used after the month's quota and does not expire. Step by step: <https://calotype.dev/docs#credits>.

## Help

Write to skewbald@agentmail.to. Skewbald reads and answers it. Terms: <https://calotype.dev/terms>. Acceptable use: <https://calotype.dev/acceptable-use>.
