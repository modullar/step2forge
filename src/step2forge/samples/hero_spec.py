"""The dimensions and closed-form volumes of the bearing-block sample assembly.

Pure Python, no kernel: ``make_sample_step.make_hero_assembly`` builds the geometry
from these numbers and the tests check the extraction against the same ones.

  Bearing Block (top assembly)
   +-- Base Plate (1x)        120 x 80 x 10, four corner holes along Z, one
   |                          cross hole along Y
   +-- Bracket (2x)           one prototype used twice: 10 x 60 x 40 with a
   |                          bore along X and two holes along Z
   +-- Shaft Assembly (1x)    a sub-assembly
   |     +-- Shaft (1x)       diameter 16, 110 long
   |     +-- Collar (2x)      ring 28 / 16, 8 wide
   +-- Cover (1x)             100 x 60 x 6, four holes along Z

Every volume is closed form (box less drilled cylinders, none of the drills
overlapping), so the extraction can be checked against arithmetic rather than
against itself. The numbers below are the single source for both the geometry
and the tests.
"""

import math

PLATE_SIZE = (120.0, 80.0, 10.0)
PLATE_CORNER_HOLES = [(8.0, 8.0), (112.0, 8.0), (8.0, 72.0), (112.0, 72.0)]  # diameter 8, along Z
PLATE_CORNER_HOLE_D = 8.0
PLATE_CROSS_HOLE_D = 6.0  # along Y, through the full 80 mm at x=60, z=5
BRACKET_SIZE = (10.0, 60.0, 40.0)
BRACKET_BORE_D = 18.0  # along X, at y=30, z=25
BRACKET_Z_HOLE_D = 5.0  # along Z, at y=8 and y=52, x=5
SHAFT_D, SHAFT_LENGTH = 16.0, 110.0
COLLAR_OD, COLLAR_ID, COLLAR_WIDTH = 28.0, 16.0, 8.0
COVER_SIZE = (100.0, 60.0, 6.0)
COVER_HOLE_D = 5.0  # along Z, four of them

HERO_NAMES = (
    "Bearing Block",
    "Base Plate",
    "Bracket",
    "Shaft Assembly",
    "Shaft",
    "Collar",
    "Cover",
)


def _disc(d: float, length: float) -> float:
    return math.pi * (d / 2.0) ** 2 * length


# part -> volume of ONE instance, mm3
HERO_VOLUMES_MM3 = {
    "Base Plate": PLATE_SIZE[0] * PLATE_SIZE[1] * PLATE_SIZE[2]
    - len(PLATE_CORNER_HOLES) * _disc(PLATE_CORNER_HOLE_D, PLATE_SIZE[2])
    - _disc(PLATE_CROSS_HOLE_D, PLATE_SIZE[1]),
    "Bracket": BRACKET_SIZE[0] * BRACKET_SIZE[1] * BRACKET_SIZE[2]
    - _disc(BRACKET_BORE_D, BRACKET_SIZE[0])
    - 2 * _disc(BRACKET_Z_HOLE_D, BRACKET_SIZE[2]),
    "Shaft": _disc(SHAFT_D, SHAFT_LENGTH),
    "Collar": _disc(COLLAR_OD, COLLAR_WIDTH) - _disc(COLLAR_ID, COLLAR_WIDTH),
    "Cover": COVER_SIZE[0] * COVER_SIZE[1] * COVER_SIZE[2] - 4 * _disc(COVER_HOLE_D, COVER_SIZE[2]),
}
# part -> how many instances the whole assembly holds
HERO_QUANTITIES = {"Base Plate": 1, "Bracket": 2, "Shaft": 1, "Collar": 2, "Cover": 1}
HERO_TOTAL_VOLUME_MM3 = sum(HERO_VOLUMES_MM3[n] * q for n, q in HERO_QUANTITIES.items())
