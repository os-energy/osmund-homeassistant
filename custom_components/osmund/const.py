"""Constants for the Osmund integration."""

import logging
from datetime import time, timedelta
from typing import Final

DOMAIN: Final = "osmund"
LOGGER = logging.getLogger(__package__)

DOCS_URL: Final = "https://osmundenergi.dk/docs/osmund-api/"
KEY_URL: Final = "https://osmundenergi.dk/min-side#api"
# Sent with every call, so the API can tell Home Assistant from other tools.
USER_AGENT: Final = "osmund-ha (Home Assistant)"

# The Danish calendar decides "today" and "tomorrow" for prices, whatever time
# zone Home Assistant runs in.
DANISH_TIME_ZONE: Final = "Europe/Copenhagen"

# The call budget (docs, "Limits"): 120 calls an hour and 1000 a Danish day for
# ALL of a customer's keys together. One update reads the locations (one call)
# and, per location, only the price days it does not hold yet:
#   locations: 24 * 60 / 30 = 48 calls a day
#   prices:    today once, tomorrow from TOMORROW_FROM until it is ready
# That is about 50 to 60 calls a day for one location, leaving the rest of the
# budget to whatever else the customer runs with a key.
UPDATE_INTERVAL: Final = timedelta(minutes=30)
TOMORROW_FROM: Final = time(13, 0)

# Consumption, cost, standby and invoices change a few times a day at most
# (docs, "New data"): readings arrive 14 to 43 hours after the hour, and the
# cost follows them. They are read once an hour, and only what is new:
#   consumption: when consumptionThrough moves, and the last REFRESH_DAYS once a day
#   cost:        when ratedThrough moves, and this and last month once a day
#   standby:     once a day
#   invoices:    every INVOICES_EVERY
# A first setup reads up to BACKFILL_DAYS back, at most USAGE_CALLS_PER_UPDATE
# calls an hour, so it never takes a big bite of the customer's budget.
USAGE_INTERVAL: Final = timedelta(hours=1)
USAGE_CALLS_PER_UPDATE: Final = 10
BACKFILL_DAYS: Final = 365
REFRESH_DAYS: Final = 5
INVOICES_EVERY: Final = timedelta(hours=6)
# The API answers at most 31 days of hours at a time.
CONSUMPTION_DAYS_PER_CALL: Final = 31
