# Grocy Shopping

## Settings

- **Grocy address**: where Grocy answers, with the port, such as `http://192.168.1.10:9192`.
- **Grocy API key**: in Grocy, open the wrench menu, then **Manage API keys**.
- **Daily price check**: time of day, such as `07:00`.
- **Notify this phone**: the notify action without `notify.`, such as `mobile_app_pixel`. Leave it
  empty to get notifications inside Home Assistant only.

## Receipts

Open **Shopping** in the sidebar and add the PDF from the Rimi app. Nothing goes into Grocy before
you confirm it. **Enter due dates** shows all items on one screen; dates already filled in come from
the product's default due days in Grocy. Forgot them? Open the receipt later and use the same button:
it then changes the dates of what is still in stock.

A date you enter also becomes the product's default due days, counted from the receipt's date. For items
not in stock yet, that happens when you add them. Leaving a date empty doesn't change the default.

If a receipt has a letter that hasn't been seen before, the app shows it in the picture and asks
which one it is.

## Prices

Products are found by their Rimi and Selver links. Open **Products → To link** to add missing links,
or to say that a shop doesn't sell a product.

Products without a picture get one from Rimi, or from Selver if Rimi has none. A picture that is
already in Grocy is never replaced.
