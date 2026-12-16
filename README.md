# Grocy Shopping

A Home Assistant app (formerly add-on) for people who use [Grocy](https://grocy.info) and shop
at Rimi and Selver in Estonia.

- **Rimi receipts into Grocy.** Upload the PDF from the Rimi app, check the items, enter due dates
  and add them to the stock. New products get their group, location, package size and nutrition
  from rimi.ee. You can also save only the products, without stock.
- **Daily prices.** Rimi and Selver prices, card prices and prices per kg or litre are saved in
  Grocy product fields, and you're told where the shops disagree about size or nutrition.
- **Product pictures.** Products without a picture get one from the shop.

This is a hobby project and isn't connected to Rimi, Selver or Grocy.

## Install

Needs Home Assistant OS on a 64-bit machine (aarch64 or amd64) and a running Grocy.

1. In Home Assistant, open **Settings → Apps → Install app**, then **⋮ → Repositories**.
2. Add `https://github.com/Drigster/grocy-shopping`.
3. Install **Grocy Shopping**, then fill in the Grocy address and API key on its **Configuration** tab.
4. Start it and open **Shopping** in the sidebar.

New versions then show up as normal updates.

## Development

`grocy_shopping/app/server.py` and `index.html` are the page. The work is done by three scripts in
`grocy_shopping/app/bin`, which also run on their own in a terminal:

| Script | What it does |
|---|---|
| `grocy-prices` | prices, package sizes, nutrition and pictures from both shops |
| `grocy-receipt` | adds receipts to Grocy, with a preview |
| `rimi-receipt` | reads the receipt PDF |

`build.sh` copies these scripts from `~/.local/bin` into the app, for when they are developed there.

To try the page without Home Assistant, put the options in `options.json` in an empty folder and run
`HOME=/that/folder python3 grocy_shopping/app/server.py --dev`, then open http://127.0.0.1:8099.

For a release, raise `version` in `grocy_shopping/config.yaml` and add a note to
`grocy_shopping/CHANGELOG.md`.
