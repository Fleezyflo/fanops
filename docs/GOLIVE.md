# Publishing: the two ways, and what is safe

The steps of a first run are in [RUNBOOK.md](RUNBOOK.md). This page says what publishes where, how to post by hand, and what
FanOps does so that nothing goes out twice or by mistake.

Whichever way you take, you create each fan account yourself and connect it with the platform's own consent. Platforms can also
see that several accounts are run together, however they are posted to ([RISK.md](runbooks/RISK.md)).

## FanOps sends

| Platform | Through | Connect it |
|---|---|---|
| Instagram, TikTok | [Zernio](https://docs.zernio.com), a paid service that holds each platform's review and consent | Connect the account at Zernio, then Go Live → **Discover** → **Adopt** ([costs and steps](design/zernio-switchover.md)) |
| YouTube | the YouTube Data API, from this Mac | `fanops youtube connect <handle>` ([steps](../README.md#connecting-youtube)) |

Adopt writes the channel's id (`integrations`) and its provider (`backends`) into `accounts.json`. **Go live** on the Go Live
page turns publishing on for every channel that is ready, and **Pause** stops everything. The pump sends each approved post at
its time, asks the provider what became of it, and reads its numbers.

### A channel that is not connected

A channel publishes once `accounts.json` holds its provider and its id there. Until then its posts stay `queued`, its numbers
are not read, and the other channels go on without it. `fanops doctor` and its row on the Go Live page say what to do
(`accounts.not_connected_note`).

## You post by hand

This costs nothing and needs no provider, and no numbers come in. The *Recovery & manual publish* page lists each approved post
with its clip to download and its caption. Post it, paste its link, press **Mark posted**: the post moves to Results and is not
sent again. While publishing is off, nothing goes out by itself.

## What is safe

- Publishing is off until you press **Go live**. With it off a pass makes and schedules posts and sends none.
- Only an approved post can go out. A channel whose provider has no key sends nothing, and its posts say why.
- A post is marked as being sent before it leaves, so a crash on the way never sends it twice.
- **An answer that leaves open whether a post was taken** (the line dropped, an error of the server, a duplicate) puts it into
  `needs_reconcile`, and FanOps does not send it again by itself. Every pass asks the provider about it. Look on the platform
  before you do anything by hand; `fanops resolve` then writes down what you saw.
