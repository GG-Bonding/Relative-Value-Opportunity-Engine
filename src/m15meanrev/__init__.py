"""EURGBP M15 mean reversion. Separate from the ridge fair-value engine.

The entry trigger is the z-score of the log return on the bar that just closed.
The default book is short only, at return z >= 1.80. The previous trading day's
price z only decides whether that short is allowed. A fill is the next bar's open.
"""
