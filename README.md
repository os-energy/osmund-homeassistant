# Osmund for Home Assistant

Electricity prices, consumption, cost and invoices from Osmund in Home Assistant, from the [Osmund API](https://osmundenergi.dk/docs/osmund-api/). The integration only reads.

> [!NOTE]
> The Osmund API is in beta. See [Access](https://osmundenergi.dk/docs/osmund-api/#tag/access) in the API documentation for who can use it.

## What you get

### For each location

One device per location your key can read. Amounts are in kroner with VAT.

| Sensor | What it shows |
| --- | --- |
| Electricity price now | The price of the current hour, or quarter hour where your meter measures quarter hours and your key can read consumption, in kr/kWh. Its attributes hold today's and tomorrow's prices for a chart. |
| Lowest electricity price today | The cheapest interval today, with its start and end. |
| Highest electricity price today | The most expensive interval today, with its start and end. |
| Cost this month | What this month's electricity has cost so far, with subscriptions. |
| Standby | What the location draws when nothing is switched on, in kW, for the latest full month. |
| Measured through | When the newest meter reading ends. Readings arrive 14 to 43 hours after the hour. |

Tomorrow's prices arrive in the afternoon. Until then, `tomorrow` is empty and `tomorrow_valid` is `false`.

### For your account

| Sensor | What it shows |
| --- | --- |
| Latest invoice | The total of your newest invoice. Its attributes hold the invoice lines. |
| Outstanding | What you have not paid yet. |
| Key expires | When your key stops working. |

## The Energy dashboard

Each location gets two statistics, back to a year before you set it up:

- **`<location>` consumption**: kWh for each hour.
- **`<location>` cost**: each day's cost per kWh in kroner with VAT, without subscriptions. It is shown on the first hour of the day, because the API has the cost per day, not per hour.

To use them:

1. Go to **Settings → Dashboards → Energy**, and choose **Add grid connection**.
2. Under **Energy imported from grid**, choose **`<location>` consumption**.
3. Under **Cost tracking**, choose **Use an entity tracking the total costs**, and then **`<location>` cost**.

The first time, the integration reads the year back a few calls an hour, so the history fills in over the first hours.

## Install

<!-- ha-marketplace:exclude-start -->
Open this repository in the Marketplace of your Home Assistant, and install **Osmund**. It needs Home Assistant 2026.11 or later.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=os-energy&repository=osmund-homeassistant&category=integration)
<!-- ha-marketplace:exclude-end -->

1. Create a personal key on [My page](https://osmundenergi.dk/min-side#api) under **API access**. It starts with `osm_` and is shown only once.
2. In Home Assistant, go to **Settings → Devices & services → Add integration**, choose **Osmund**, and paste the key.

When the key expires or is revoked, Home Assistant asks for a new one from the same Osmund account.

## How often it asks

About 60 to 70 calls a day for one location, and up to 10 more an hour in the first hours while it reads the year back. The calls count toward your key's [limits](https://osmundenergi.dk/docs/osmund-api/#tag/limits).

## Help

Report a bug in [Issues](https://github.com/os-energy/osmund-homeassistant/issues), write to [Osmund's customer service](https://osmundenergi.dk/kundeservice), or ask in the [Osmund Pro community on Facebook](https://www.facebook.com/groups/1178697878016292/).
