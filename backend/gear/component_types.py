"""The component vocabulary of issue #690, kept in one place per backend (mirrors
backend_java's gear/ComponentTypes.java - prefills are shared server-side data, not
hard-coded in the frontend).

- COMPONENT_TYPE_CHOICES is the ``component.type`` domain (the migration's CHECK
  constraint lists the same values; a new type needs both).
- MULTI_ALLOWED_TYPES may be fitted several times to one bike at a time; every other
  type is one-per-bike, enforced per installation date range in gear/views.py.
- SUGGESTED_LIMITS are create-form prefills only - a user (or import) can set any
  limits they like.
"""

# The 21 values of component.type, in issue #690's order. Django needs (value, label)
# pairs for choices; the labels are display-only, so they reuse the value.
COMPONENT_TYPE_VALUES = [
    "chain",
    "cassette",
    "chainrings",
    "tyre_front",
    "tyre_rear",
    "inner_tube",
    "tubeless_sealant",
    "brake_pads",
    "brake_rotors",
    "brake_fluid",
    "bar_tape",
    "cables_housing",
    "bottom_bracket",
    "jockey_wheels",
    "headset",
    "hubs_bearings",
    "saddle",
    "pedals",
    "wheelset",
    "power_meter",
    "other",
]

COMPONENT_TYPE_CHOICES = [(value, value) for value in COMPONENT_TYPE_VALUES]

# Exceptions to one-per-type: tubes and power meters come in sets/spares, and 'other' is
# deliberately unconstrained (it's also what every pre-#690 component became).
MULTI_ALLOWED_TYPES = {"other", "inner_tube", "power_meter"}

# Suggested (limit_km, limit_days) prefills; None means "no suggested limit for that
# axis". Same table as backend_java's ComponentTypes.SUGGESTED.
SUGGESTED_LIMITS = {
    "chain": (4000, None),
    "cassette": (12000, None),
    "chainrings": (20000, None),
    "tyre_front": (4000, None),
    "tyre_rear": (3000, None),
    "tubeless_sealant": (None, 120),
    "brake_pads": (2000, None),
    "brake_rotors": (15000, None),
    "brake_fluid": (None, 365),
    "bar_tape": (10000, 365),
    "cables_housing": (8000, 365),
    "bottom_bracket": (15000, None),
    "jockey_wheels": (15000, None),
    "headset": (20000, None),
    "hubs_bearings": (20000, None),
}


def suggested_limits(component_type: str) -> tuple[int | None, int | None]:
    return SUGGESTED_LIMITS.get(component_type, (None, None))
