"""Consistency checks for the gfpex default PEX rules of GF180MCU."""

from __future__ import annotations

from itertools import pairwise

import gfpex
import gfschema

from gf180mcu.layers import LAYER
from gf180mcu.pex.rules import DEFAULT_PEX_RULES_CONFIG as CFG

# Carried over unchanged from KPEX (gf-pex gfpexconfg/gf180mcuD.py): the capacitance tables use LVPWELL,
# which has no LayerInfo. Remove it from here once a LVPWELL layer is added.
KNOWN_UNRESOLVED = {"LVPWELL"}

# The layers the gf180mcu/lvs/rules.py MOS templates name as their terminals' contact_landing_layer
LVS_CONTACT_LANDING_LAYERS = {"Nplus", "Pplus", "Poly2"}


def test_default_rules_is_technology() -> None:
    assert isinstance(CFG, gfschema.Technology)


def test_round_trip(tmp_path) -> None:
    path = tmp_path / "gf180mcu_pex.json"
    gfpex.techfile_save_json(CFG, path)
    assert gfpex.techfile_load_json(path) == CFG


def test_names_resolve() -> None:
    layers = {layer.name for layer in CFG.layers}
    contacts = gfpex.techfile_get_stack_contacts(CFG)
    stack_names = {
        stack_layer.name
        for stack_layer in CFG.process_stack.layers
        if stack_layer.WhichOneof("parameters")
        in ("metal_layer", "diffusion_layer", "nwell_layer")
    }
    assert stack_names <= layers
    for contact in contacts:
        assert {contact.layer_below, contact.metal_above} <= layers, contact.name

    # Contacts are named after their computed layers (m1_nsd_con, ...) and vias keep their KPEX names (Via1_con, ...), so contact and via
    # resistances may refer to a stack contact instead of a LayerInfo.
    known = layers | {contact.name for contact in contacts}
    resistance = CFG.process_parasitics.resistance
    capacitance = CFG.process_parasitics.capacitance
    used = (
        {row.layer_name for row in resistance.layers}
        | {
            name
            for row in resistance.contacts
            for name in (row.contact_name, row.device_layer_name, row.layer_above)
        }
        | {row.via_name for row in resistance.vias}
        | {row.layer_name for row in capacitance.substrates}
        | {
            name
            for row in capacitance.overlaps
            for name in (row.top_layer_name, row.bottom_layer_name)
        }
        | {row.layer_name for row in capacitance.sidewalls}
        | {
            name
            for row in capacitance.sideoverlaps
            for name in (row.in_layer_name, row.out_layer_name)
        }
    )
    assert used - known == KNOWN_UNRESOLVED


def test_gds_pairs_match_layer_map() -> None:
    for layer in CFG.layers:
        expected = getattr(LAYER, layer.name.lower())
        pair = layer.drawing_gds_pair
        assert (pair.layer, pair.datatype) == tuple(expected), layer.name
        if layer.HasField("label_gds_pair"):
            label = getattr(LAYER, f"{layer.name.lower()}_label")
            pair = layer.label_gds_pair
            assert (pair.layer, pair.datatype) == tuple(label), layer.name


def test_every_metal_declares_its_pin_and_label_layers() -> None:
    """LVS pins sit on the metals' pin layers; gfpex maps them back to their metal through pin_gds_pair."""
    metals = [layer for layer in CFG.layers if layer.name.startswith("Metal")]
    assert len(metals) == 6
    for layer in metals:
        pin = getattr(LAYER, f"{layer.name.lower()}_pin")
        label = getattr(LAYER, f"{layer.name.lower()}_label")
        assert (layer.pin_gds_pair.layer, layer.pin_gds_pair.datatype) == tuple(pin), (
            layer.name
        )
        assert (layer.label_gds_pair.layer, layer.label_gds_pair.datatype) == tuple(
            label
        ), layer.name


def test_metal_z_increases() -> None:
    metals = [
        stack_layer.metal_layer
        for stack_layer in CFG.process_stack.layers
        if stack_layer.HasField("metal_layer")
    ]
    assert len(metals) > 1
    for below, above in pairwise(metals):
        assert above.z >= below.z + below.thickness


def test_z_lookup_covers_contacts() -> None:
    z_lookup = gfpex.techfile_build_layer_z_lookup(CFG)
    contacts = gfpex.techfile_get_stack_contacts(CFG)
    assert contacts
    assert all(contact.name in z_lookup for contact in contacts)


def test_contacts_price_the_lvs_landing_layers() -> None:
    """gfpex prices a contact with no device layer below it by its LVS terminal's contact_landing_layer, and reaches a
    stack contact (m1_nsd_con) through the drawing layer of its computed layer (Contact)."""
    cache = gfpex.technology_build_extraction_cache(CFG)
    assert LVS_CONTACT_LANDING_LAYERS <= set(cache.contact_resistance_by_device_layer)
    for landing_layer in LVS_CONTACT_LANDING_LAYERS:
        contacts_above = cache.bottom_up_connectivity[landing_layer]
        assert {
            cache.drawing_layer_by_computed_layer[name] for name in contacts_above
        } == {"Contact"}
