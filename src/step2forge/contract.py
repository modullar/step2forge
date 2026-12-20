"""Constants that define what the reader reports and when it declines.

Pure Python on purpose: importing this never needs OpenCASCADE, so code that
only reads the contract (a service, a test) can do so without the kernel.
"""

from __future__ import annotations

# Version of the payload layout the reader produces.
SCHEMA = 1

# The kinds of feature a part listing can hold: a wall (a pair of parallel
# surfaces), a hole (a cylindrical bore) and a flat or curved face.
FEATURE_KINDS = ("wall", "hole", "face")
# The surface types a wall can be made of.
WALL_SURFACES = ("cylinder", "plane")
# Repair levels tried, in order, on a solid that does not pass validation.
HEAL_LEVELS = ("L0", "L1", "L2")

# A group of cylinder faces is a hole only when together they cover this
# fraction of a full turn.
FULL_REVOLUTION_FRACTION = 0.99
# Most holes and walls listed per part, after sorting by id.
MAX_FEATURES_PER_PART = 40
# Most faces listed per part, largest planar ones first, on top of the features.
MAX_FACES_PER_PART = 12
# A pair of parallel planes counts as a wall when its spacing is at most this
# fraction of the part's largest bounding-box extent.
MAX_WALL_DEPTH_FRACTION = 0.15

# Reasons the reader declines a part rather than reporting it, in the order
# the stages raise them: leaf lookup, then the check that the part is one
# valid solid.
READ_REFUSAL_CODES = (
    "part_not_found",
    "ambiguous_part",
    "multi_solid_leaf",
    "not_a_solid",
    "invalid_geometry",
)
