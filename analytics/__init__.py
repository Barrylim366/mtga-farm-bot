"""Local, offline analytics for the MTGA farm bot.

Two datasets are recorded by :mod:`analytics.data_log` (matches and safety
concedes), and :mod:`analytics.report` turns them into a standalone interactive
HTML page. Nothing here talks to the network or to a model, and nothing here can
break a match: every entry point is guarded.
"""
