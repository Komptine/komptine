-- The regime of a company car (art. 66 CIR92, law of 25 November 2021) follows the day it
-- was ordered, or its lease contract signed, which can be months before the delivery the
-- register dates. Empty, the acquisition date stands in, as before.
ALTER TABLE vehicles ADD COLUMN order_date TEXT;
