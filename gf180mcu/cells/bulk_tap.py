"""Bulk (body) tap: metal1 → contacts → doped COMP, sized from the DRC rules passed in."""

from __future__ import annotations

from math import floor
from typing import Literal, TypedDict

import gdsfactory as gf

from gf180mcu.layers import layer

__all__ = ["GF180_BULK_TAP_RULES", "BulkTapRules", "bulk_tap"]


class BulkTapRules(TypedDict):
    """DRC values (um) a bulk tap is built from."""

    contact_size: float
    contact_space: float
    active_enclosure_of_contact: float
    metal1_enclosure_of_contact: float
    implant_enclosure_of_active: float
    nwell_enclosure_of_active: float
    nwell_min_width: float


GF180_BULK_TAP_RULES = BulkTapRules(
    contact_size=0.22,  # CO.1
    contact_space=0.25,  # CO.2a
    active_enclosure_of_contact=0.07,  # CO.4
    metal1_enclosure_of_contact=0.06,  # CO.6a (end-of-line value, applied on all sides)
    implant_enclosure_of_active=0.16,  # NP.5b / PP.5b / NP.5di
    nwell_enclosure_of_active=0.12,  # DF.4d_3.3V
    nwell_min_width=0.86,  # NW.1a_3.3V
)


@gf.cell
def bulk_tap(
    doping: Literal["n", "p"] = "p",
    width: float = 1.0,
    rules: BulkTapRules = GF180_BULK_TAP_RULES,
) -> gf.Component:
    """Return a bulk tap: a row of contacts on N+ (n-well tap, PMOS body) or P+ (substrate tap, NMOS body) COMP.

    Args:
        doping: "n" for an N+ tap inside an n-well, "p" for a P+ substrate tap.
        width: COMP length along x in um.
        rules: DRC values the geometry is derived from.
    """
    size, space = rules["contact_size"], rules["contact_space"]
    active_enclosure = rules["active_enclosure_of_contact"]
    columns = max(1, floor((width - 2 * active_enclosure + space) / (size + space)))
    width = max(width, columns * size + (columns - 1) * space + 2 * active_enclosure)
    height = size + 2 * active_enclosure

    c = gf.Component()
    c.add_ref(gf.c.rectangle((width, height), layer=layer["comp"], centered=True))
    implant = rules["implant_enclosure_of_active"]
    c.add_ref(
        gf.c.rectangle(
            (width + 2 * implant, height + 2 * implant),
            layer=layer["nplus" if doping == "n" else "pplus"],
            centered=True,
        )
    )
    if doping == "n":
        nwell = max(
            rules["nwell_enclosure_of_active"], (rules["nwell_min_width"] - height) / 2
        )
        c.add_ref(
            gf.c.rectangle(
                (width + 2 * nwell, height + 2 * nwell),
                layer=layer["nwell"],
                centered=True,
            )
        )

    span = columns * size + (columns - 1) * space
    for i in range(columns):
        cut = c.add_ref(
            gf.c.rectangle((size, size), layer=layer["contact"], centered=True)
        )
        cut.dmove((-span / 2 + size / 2 + i * (size + space), 0))

    metal = rules["metal1_enclosure_of_contact"]
    metal_width = span + 2 * metal
    c.add_ref(
        gf.c.rectangle(
            (metal_width, size + 2 * metal), layer=layer["metal1"], centered=True
        )
    )
    c.add_port(
        "BULK",
        center=(0, 0),
        width=metal_width,
        orientation=90,
        layer=layer["metal1"],
        port_type="electrical",
    )
    c.flatten()
    return c
