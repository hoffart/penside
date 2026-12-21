"""Vendored from rmc (https://github.com/ricklupton/rmc), MIT License, see LICENSE in this folder.

Only the SVG exporter (svg.py) and its pen definitions (writing_tools.py) are used, copied from
commit d140843eca0eed59a1211b26560a01cd530bcd65. Changes from upstream:
- writing_tools.Pen.create: the pixel eraser gets an RGBA color (white, as on the device)
  instead of the bare color id 2, which made every page with an eraser stroke fail to render.
"""
