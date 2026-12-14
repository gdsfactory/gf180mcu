"""gflvs LVS rules for gf180mcu: layers, tracer connectivity, device templates and run config.

Usage::

    import gflvs
    from gf180mcu.lvs.rules import DEFAULT_LVS_CONFIG

    library = gflvs.layout_component_to_gdstk_library(component, build_dir)
    is_clean, extracted_netlist, layout_to_netlist, report = gflvs.run_lvs(
        reference_netlist, library, DEFAULT_LVS_CONFIG
    )

Flip the flags below and call `build_lvs_config()` for a variant config.

Targets gflvs 0.3 (`LvsConfig`, `NetlistTracerConfig`, `ElectricalConnectivityPolicies`,
`ElectricalDeviceExtractionConfig`) with gfschema 0.1 messages (`ComputedLayer`, `LayerRef`, `DeviceTemplate`).
Each template's `device_name` is the pcell name, which is also the schematic model name. gflvs extracts a device
only from a cell's own polygons, so every device PCell must be flat (cap_mim, the diodes and sc_diode call
`c.flatten()`). Templates come from the verified swarm report `templates-gf180mcu.md`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from itertools import pairwise
from typing import Any

import numpy as np
import shapely
from gflvs import (
    DEVICE_TEMPLATE_BLACKBOX_PROPERTY,
    LVS_EQUIVALENT_TERMINALS_PROPERTY,
    ElectricalConnectivityPolicies,
    ElectricalDeviceExtractionConfig,
    LayerPurpose,
    LvsConfig,
    LvsRunMode,
    NetlistTracerConfig,
    PdkLayer,
    passthrough_template_from_name,
)
from gflvs.geometry import geometry_computed_layer_leaf_layers
from gfschema import (
    ComputedLayer,
    DeviceParameterTemplate,
    DeviceTemplate,
    DeviceTerminalTemplate,
    DeviceTerminalType,
    LayerGds,
    LayerOffsetOperation,
    LayerRef,
)

from gf180mcu.layers import LAYER

# ── Flags ───────────────────────────────────────────────────────────
ENABLE_ELECTRICAL_TRACING = (
    True  # trace metal/via nets; False → electrical galvanic layers empty
)
ENABLE_DEVICE_EXTRACTION = True  # use DEVICE_TEMPLATES; False → connectivity-only LVS
ENABLE_MOSFET_TEMPLATES = True  # nfet/pfet/nfet_06v0_nvt; False → MOSFETs not extracted
ENABLE_MOSCAP_TEMPLATES = True  # cap_mos; False → MOS caps not extracted
ENABLE_MIM_TEMPLATES = True  # cap_mim; False → MIM caps not extracted
ENABLE_DIODE_TEMPLATES = True  # diode_* and sc_diode; False → diodes not extracted
ENABLE_RESISTOR_TEMPLATES = (
    True  # res (metal, poly, diffusion, nwell); False → resistors not extracted
)
ENABLE_PARAMETER_CHECK = True  # False → every template blackboxed (topology only)
HIERARCHICAL_RUN = True  # True → LVS_RUN_MODE_HIERARCHICAL (gflvs default), else FLAT
PARAMETER_RELATIVE_TOLERANCE = 1e-3  # relative tolerance for parameter comparison

LayerKey = tuple[int, int]
Polygons = list[shapely.Polygon]  # gflvs hands extractors Shapely polygons in dbu

# ── Helpers ─────────────────────────────────────────────────────────
# ponytail: duplicated per PDK repo; move to gflvs when it ships helpers
PIN = DeviceTerminalType.DEVICE_TERMINAL_TYPE_PIN
Region = LayerRef | ComputedLayer


def key(layer: Any) -> LayerKey:
    """(layer, datatype) of a PDK LAYER member."""
    return (layer.layer, layer.datatype)


def L(layer: Any) -> LayerRef:
    """LayerRef for a PDK LAYER member."""
    return LayerRef(layer=LayerGds(layer=layer.layer, datatype=layer.datatype))


def computed(region: Region) -> ComputedLayer:
    """Wrap a bare LayerRef as a ComputedLayer."""
    return (
        region
        if isinstance(region, ComputedLayer)
        else ComputedLayer(layer_ref_left=region)
    )


def grow(region: Region, distance: float) -> ComputedLayer:
    """Isotropic sizing by distance µm: confines a region to one device's neighbourhood."""
    return ComputedLayer(
        computed_layer_left=computed(region),
        offset_op=LayerOffsetOperation(offset_x=distance, offset_y=distance),
    )


def on(anchor: Region, region: Region) -> ComputedLayer:
    """Region geometry keyed on the anchor layer, so it binds to routes on that layer."""
    return computed((anchor & region) | region)


def pin(name: str, region: Region, landing: str = "") -> DeviceTerminalTemplate:
    """Electrical terminal template; *landing* names the PEX computed layer its contacts land on."""
    return DeviceTerminalTemplate(
        terminal_name=name,
        terminal_type=PIN,
        computed_layer=computed(region),
        contact_landing_layer=landing,
    )


def par(name: str, region: Region, extractor: str) -> DeviceParameterTemplate:
    """Parameter template; extractor is a gflvs built-in or a PARAMETER_EXTRACTORS name."""
    return DeviceParameterTemplate(
        name=name, computed_layer=computed(region), properties={"extractor": extractor}
    )


def tpl(
    name: str,
    terms: Sequence[DeviceTerminalTemplate],
    params: Sequence[DeviceParameterTemplate],
    properties: dict[str, str] | None = None,
) -> DeviceTemplate:
    """Device template named after its pcell (also the schematic model name)."""
    return DeviceTemplate(
        device_name=name,
        device_terminal_template=list(terms),
        device_parameter_template=list(params),
        properties=properties or {},
    )


def sum_y_size(polygons: Polygons, dbu: float) -> float:
    """Summed y extent (µm) of the region's polygons, e.g. total MOS gate width w_gate*nf (nan if empty)."""
    bounds = shapely.bounds(polygons)
    return float(np.sum(bounds[:, 3] - bounds[:, 1]) * dbu) if polygons else np.nan


def area(polygons: Polygons, dbu: float) -> float:
    """Total area (µm²) of the region (nan if empty)."""
    return float(np.sum(shapely.area(polygons)) * dbu**2) if polygons else np.nan


def perimeter(polygons: Polygons, dbu: float) -> float:
    """Total perimeter (µm) of the region (nan if empty)."""
    return float(np.sum(shapely.length(polygons)) * dbu) if polygons else np.nan


def edge_width(polygons: Polygons, dbu: float) -> float:
    """Mean long side (µm) of thin head/body interface strips: the resistor width in any orientation (nan if empty)."""
    bounds = shapely.bounds(polygons)
    sides = np.maximum(bounds[:, 2] - bounds[:, 0], bounds[:, 3] - bounds[:, 1])
    return float(np.mean(sides) * dbu) if polygons else np.nan


def connectivity(chains: Iterable[Sequence[Any]]) -> dict[LayerKey, list[LayerKey]]:
    """Symmetric layer adjacency from chains of PDK layers, e.g. (metal1, via1, metal2)."""
    neighbours: defaultdict[LayerKey, set[LayerKey]] = defaultdict(set)
    for chain in chains:
        for a, b in pairwise(map(key, chain)):
            neighbours[a].add(b)
            neighbours[b].add(a)
    return {layer: sorted(adjacent) for layer, adjacent in neighbours.items()}


# ── Layers ──────────────────────────────────────────────────────────
comp, poly2, metal1, metal2, metal3 = (
    L(LAYER.comp),
    L(LAYER.poly2),
    L(LAYER.metal1),
    L(LAYER.metal2),
    L(LAYER.metal3),
)
nplus, pplus, nwell, lvpwell, dnwell = (
    L(LAYER.nplus),
    L(LAYER.pplus),
    L(LAYER.nwell),
    L(LAYER.lvpwell),
    L(LAYER.dnwell),
)
dualgate, nat, sab, res_mk, resistor = (
    L(LAYER.dualgate),
    L(LAYER.nat),
    L(LAYER.sab),
    L(LAYER.res_mk),
    L(LAYER.resistor),
)
diode_mk, mos_cap_mk, cap_mk, fusetop = (
    L(LAYER.diode_mk),
    L(LAYER.mos_cap_mk),
    L(LAYER.cap_mk),
    L(LAYER.fusetop),
)
schottky, v5_xtor, contact = L(LAYER.schottky_diode), L(LAYER.v5_xtor), L(LAYER.contact)
# deck/foundry well diodes are marked with well_diode_mk; our PCells draw diode_mk instead (P2 below)
well_mk = diode_mk | L(LAYER.well_diode_mk)

MARKER_LAYERS: frozenset[LayerKey] = frozenset(
    key(layer)
    for layer in (
        LAYER.res_mk,
        LAYER.diode_mk,
        LAYER.well_diode_mk,
        LAYER.mos_cap_mk,
        LAYER.cap_mk,
        LAYER.schottky_diode,
        LAYER.dualgate,
        LAYER.nat,
        LAYER.v5_xtor,
        *(getattr(LAYER, f"metal{i}_res") for i in range(1, 7)),
    )
)
NO_MARKER_TEMPLATES: frozenset[str] = frozenset(
    {
        "nfet",  # 3.3 V MOS has no recognition layer (dualgate/nat only mark 6 V/native); gated on poly2&comp
        "pfet",  # same
    }
)

# Grow distances (µm). ponytail: tuned on PCell geometry; re-measure if PCell rules change
GATE_REACH = 1.0  # gate → its poly2 and contacted metal1 gate pads
SD_REACH = 2.0  # gate → S/D comp
TAP_REACH = 3.0  # gate → bulk tap comp
# gate → separate bulk tap COMP, for mos()'s glue. A tap butting the FET's implant sits 0.23 + 0.16 = 0.39
# beyond the channel (FET and tap implant enclosures of COMP): the inverter tutorial's taps bind from 0.39
# (measured). 0.4 is the smallest round value above it; the foundry 7T std cells (INV_X1_7T5P0) draw no tap, so set no bound.
BULK_TAP_GLUE_REACH = 0.4
MOSCAP_REACH = 1.0  # mos_cap_mk → gate poly2/pads and S/D comp
MIM_BOTTOM_REACH = 4.0  # cap_mk → metal2 bottom-plate route
DIODE_TAP_REACH = 2.0  # nd2ps/pd2nw junction → opposite tap comp
WELL_DIODE_REACH = 1.0  # nw2ps/pw2dw marker key → taps and well body
TAP_TO_WELL = 0.5  # tap grown to the well edge so the terminal and body bboxes touch
DW_GUARD_REACH = 4.0  # dw2ps key → p+ guard ring comp
DW_BODY_REACH = 2.0  # dw2ps key → dnwell body
SC_ANODE_GAP = 0.1  # sc_diode: cathode region excludes the anode comp grown by this
RES_HEAD_REACH = 1.0  # resistor body → its head contacts region
RES_RING_REACH = 3.0  # resistor body → guard-ring comp
RES_EDGE = 0.01  # resistor head grown into the body: a strip as long as the body width
METAL_RES_HEAD = 0.5  # metal*_res marker → metal head beyond it

# Tracer connectivity. The PDK has no Python `connectivity`; chains come from the gf180mcu KLayout LVS deck
# (gf180mcu.lvs:1061-1084, 1256-1266).
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): gf180mcu PDK lacks a Python `connectivity` list.
LAYER_CONNECTIVITY: dict[LayerKey, list[LayerKey]] = connectivity(
    [
        # comp/poly2 not traced: device bodies, would short S/D and resistor heads in any parent cell
        (LAYER.contact, LAYER.metal1),
        (LAYER.metal1, LAYER.via1, LAYER.metal2),
        (LAYER.metal2, LAYER.via2, LAYER.metal3),
        (LAYER.metal3, LAYER.via3, LAYER.metal4),
        (LAYER.metal4, LAYER.via4, LAYER.metal5),
        (LAYER.metal5, LAYER.via5, LAYER.metaltop),
        # fusetop–via2–metal3 (deck MIM-A) not traced: fusetop is a cap plate; the MIM top terminal binds on metal3
    ]
)

# A metal*_pin (n, 2) box in the top cell, named by a text on any datatype of layer n (metal*_label (n, 10)), is a
# pin on the traced metal (n, 0). Pin layers are logical, never traced.
# TODO(gflvs#216): the foundry cells (tests/lvs_data/ref_sc_INV_X1_7T5P0.gds, rm1.gds) label metal1_label (34, 10)
# on the metal with no metal1_pin box; gflvs reads only pins with a pin polygon, so those labels are not pins.
PIN_LAYERS: tuple[PdkLayer, ...] = tuple(
    PdkLayer(*key(getattr(LAYER, f"{metal}_pin")), LayerPurpose.PIN)
    for metal in ("metal1", "metal2", "metal3", "metal4", "metal5", "metaltop")
)


# ── Templates ───────────────────────────────────────────────────────
# python precedence: `-` binds tighter than `&`, `&` tighter than `|`: every step is parenthesised
# Terminal names are the PCell logical pin names (Drain, Gate, ...; the pins group indexed Drain_k ports).


def mos(name: str, gate: Region, sd_imp: Region, tap_imp: Region) -> DeviceTemplate:
    """MOSFET (SPICE D G S B); w = w_gate*nf, Drain/Source alternate left to right (Drain_0 leftmost)."""
    # well-aware: an nmos's S/D and tap lie outside nwell, a pmos's inside, so in a compact layout one
    # transistor never takes the other's diffusion
    is_nmos = name.startswith("n")
    in_well = (
        (lambda region: region - nwell) if is_nmos else (lambda region: region & nwell)
    )
    sd = ((comp & in_well(sd_imp)) & grow(gate, SD_REACH)) - poly2
    tap = (comp & in_well(tap_imp)) & grow(gate, TAP_REACH)
    # PEX prices a contact by the implant under it (gf180mcu/pex/rules.py computed layers)
    sd_landing, tap_landing = ("Nplus", "Pplus") if is_nmos else ("Pplus", "Nplus")
    return tpl(
        name,
        [
            pin("Drain/Source", on(metal1, sd), sd_landing),
            # contacted metal1 gate pads only: metal1 merely crossing poly (rails, straps) must not join Gate.
            # TODO(gflvs): a gate contacted only on poly2 gets no Gate (poly2 isn't traced; verify R2).
            pin("Gate", ((metal1 & contact) & poly2) & grow(gate, GATE_REACH), "Poly2"),
            # TODO(gflvs): Bulk is a tap within TAP_REACH only; substrate/well bulk isn't modelled (verify R3).
            pin("Bulk", on(metal1, tap), tap_landing),
        ],
        [
            par("l", poly2 & grow(gate, GATE_REACH), "length"),
            par(
                "w", gate, "sum_y_size"
            ),  # schematic w = w_gate*nf (report used the per-finger mean)
            par("nf", gate, "count"),
            # glue: reaches a separate tap, so Bulk joins the device (gflvs groups regions by bbox overlap)
            # TODO(gflvs#133): bbox grouping also merges same-type FETs whose gates are within
            # 2 * BULK_TAP_GLUE_REACH; drop the glue once grouping selects by interaction.
            par("glue", grow(gate, BULK_TAP_GLUE_REACH), "count"),
        ],
        # S/D are symmetric: LVS may swap them
        {LVS_EQUIVALENT_TERMINALS_PROPERTY: "Drain,Source"},
    )


ngate = (((poly2 & comp) & nplus) - nwell) - mos_cap_mk
pgate = (((poly2 & comp) & pplus) & nwell) - mos_cap_mk
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): nfet/pfet with nf>1 don't strap their D/S/G fingers (KLayout sees nf chained devices).
# One device name per pcell, so the deck's voltage variants (comments) share it: LVS doesn't tell 3.3/5/6 V apart.
# TODO(gflvs): gflvs numbers devices per template, so two same-named templates matching in one flat cell give
# duplicate device names (`cell/nfet_0<nfet>` twice), here and in the diode, cap_mos and res lists.
MOSFET_TEMPLATES = [
    # nmos_3p3. CONFIDENCE: HIGH
    mos("nfet", ((ngate - dualgate) - nat) - v5_xtor, nplus, pplus),
    # nmos_5p0. CONFIDENCE: MEDIUM (deck/foundry 5 V std cells only; no 5 V PCell)
    mos("nfet", ((ngate & dualgate) & v5_xtor) - nat, nplus, pplus),
    # nmos_6p0. CONFIDENCE: HIGH
    mos("nfet", ((ngate & dualgate) - nat) - v5_xtor, nplus, pplus),
    # pmos_3p3. CONFIDENCE: HIGH
    mos("pfet", (pgate - dualgate) - v5_xtor, pplus, nplus),
    # pmos_5p0. CONFIDENCE: MEDIUM (deck/foundry 5 V std cells only; no 5 V PCell)
    mos("pfet", (pgate & dualgate) & v5_xtor, pplus, nplus),
    # pmos_6p0. CONFIDENCE: HIGH
    mos("pfet", (pgate & dualgate) - v5_xtor, pplus, nplus),
    # nmos_6p0_nat. CONFIDENCE: HIGH
    mos("nfet_06v0_nvt", ((ngate & nat) & dualgate) - v5_xtor, nplus, pplus),
]


def moscap(body: Region, imp: Region) -> DeviceTemplate:
    """MOS capacitor (SPICE gate source_drain); S/D (or tap) comp carries the gate implant in every deck variant."""
    sd = ((comp & imp) & grow(body, MOSCAP_REACH)) - poly2
    return tpl(
        "cap_mos",
        [
            pin("gate", ((metal1 & contact) & poly2) & grow(body, MOSCAP_REACH)),
            pin("source_drain", on(metal1, sd)),
        ],
        [
            par("c_length", poly2 & grow(body, MOSCAP_REACH), "x_size"),
            par("c_width", body, "y_size"),
        ],
    )


# Names and bodies follow the deck (gf180mcu.lvs:951-985, 1739-1782): the cap is the gate (poly2 & comp)
# under mos_cap_mk; *_b = gate implant same as its well (n+ in nwell, p+ in p-substrate). *_dw: not covered.
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): cap_mos(type="cap_pmos") draws the nmos layers, so it extracts as nmoscap_*_b.
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): cap_mos draws poly 0.36 wide when lc < 0.36, so c_length extracts as 0.36.
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): cap_mos(volt="3.3V") draws no comp under the poly (no channel): nothing extracts.
mc_gate = ((poly2 & comp) & mos_cap_mk) - dnwell
mc_n, mc_p = mc_gate & nplus, mc_gate & pplus
MOSCAP_TEMPLATES = [
    # nmoscap_3p3. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap(((mc_n & lvpwell) - nwell) - dualgate, nplus),
    # nmoscap_6p0. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap(((mc_n & lvpwell) - nwell) & dualgate, nplus),
    # pmoscap_3p3. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap((mc_p & nwell) - dualgate, pplus),
    # pmoscap_6p0. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap((mc_p & nwell) & dualgate, pplus),
    # nmoscap_3p3_b. CONFIDENCE: LOW (the 3.3 V PCell has no comp, see TODO)
    moscap((mc_n & nwell) - dualgate, nplus),
    # nmoscap_6p0_b. CONFIDENCE: HIGH for lc >= 0.36
    moscap((mc_n & nwell) & dualgate, nplus),
    # pmoscap_3p3_b. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap((mc_p - nwell) - dualgate, pplus),
    # pmoscap_6p0_b. CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap((mc_p - nwell) & dualgate, pplus),
]

# CONFIDENCE: MEDIUM (verified only after flattening)
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): cap_mim has no metal2 bottom plate under fusetop, the bottom port sits in that hole,
# and MIM-B is not implemented.
MIM_TEMPLATES = [
    tpl(
        "cap_mim",  # deck mim_single_2p0fF (mim_option A, mim_cap 2)
        [
            pin("top", (metal3 & fusetop) & cap_mk),
            pin("bottom", metal2 & grow(cap_mk, MIM_BOTTOM_REACH)),
        ],
        [
            par("c_length", fusetop & cap_mk, "y_size"),
            par("c_width", fusetop & cap_mk, "x_size"),
        ],
    )
]


def diode(name: str, anode: Region, cathode: Region, body: Region) -> DeviceTemplate:
    """Diode (SPICE anode cathode); area in µm², pj in µm."""
    return tpl(
        name,
        [pin("anode", on(metal1, anode)), pin("cathode", on(metal1, cathode))],
        [par("area", body, "area"), par("pj", body, "perimeter")],
    )


def tap_to(tap: Region, well: Region) -> ComputedLayer:
    """Tap grown to the well edge, so the tap and body bboxes touch."""
    return grow(tap, TAP_TO_WELL) - well


def lv(x: Region) -> ComputedLayer:
    """3.3 V variant: outside dualgate."""
    return x - dualgate


def hv(x: Region) -> ComputedLayer:
    """6 V variant: under dualgate."""
    return x & dualgate


np_k = (((comp & nplus) & diode_mk) - nwell) - dnwell
pn_a = ((comp & pplus) & diode_mk) & nwell
nwp_key = (well_mk & nplus) & nwell
dnwpw_key = ((well_mk & pplus) & lvpwell) & dnwell
dnwps_key = ((well_mk & nplus) & dnwell) - lvpwell
sc_key = schottky & dnwell
sc_a = (comp & sc_key) - nplus
DIODE_TEMPLATES = [
    # CONFIDENCE: HIGH (flattened PCell)
    diode(
        "diode_nd2ps",  # deck np_3p3
        ((comp & pplus) & grow(np_k - dualgate, DIODE_TAP_REACH)) - nwell,
        np_k - dualgate,
        np_k - dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    diode(
        "diode_nd2ps",  # deck np_6p0
        ((comp & pplus) & grow(np_k & dualgate, DIODE_TAP_REACH)) - nwell,
        np_k & dualgate,
        np_k & dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    diode(
        "diode_pd2nw",  # deck pn_3p3
        pn_a - dualgate,
        ((comp & nplus) & nwell) & grow(pn_a - dualgate, DIODE_TAP_REACH),
        pn_a - dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    diode(
        "diode_pd2nw",  # deck pn_6p0
        pn_a & dualgate,
        ((comp & nplus) & nwell) & grow(pn_a & dualgate, DIODE_TAP_REACH),
        pn_a & dualgate,
    ),
    # well diodes: 3p3/6p0 split on dualgate, as the deck (gf180mcu.lvs:770-788)
    # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): diode_nw2ps/pw2dw/dw2ps draw diode_mk, not well_diode_mk, and no metal1 at all.
    *(
        d
        for v, volt in (
            (lv, "3p3"),
            (hv, "6p0"),
        )
        for d in (
            # CONFIDENCE: MEDIUM (no metal1 at the ports: comp+implant+well only)
            # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): area semantics differ. The deck measures nwp area on the p+ tap inside
            # well_diode_mk; diode_schematic uses the nwell, (wa+0.32)*(la+0.32). PCell semantics kept here,
            # so foundry nwp area/pj don't match the deck.
            diode(
                "diode_nw2ps",  # deck nwp_{volt}
                tap_to(
                    ((comp & pplus) & grow(v(nwp_key), WELL_DIODE_REACH)) - nwell, nwell
                ),
                ((comp & nplus) & nwell) & grow(v(nwp_key), WELL_DIODE_REACH),
                nwell & grow(v(nwp_key), WELL_DIODE_REACH),
            ),
            # CONFIDENCE: MEDIUM (no metal1 at the ports: comp+implant+well only)
            diode(
                "diode_pw2dw",  # deck dnwpw_{volt}
                ((comp & pplus) & lvpwell) & grow(v(dnwpw_key), WELL_DIODE_REACH),
                tap_to(
                    (((comp & nplus) & dnwell) & grow(v(dnwpw_key), WELL_DIODE_REACH))
                    - lvpwell,
                    lvpwell,
                ),
                # whole lvpwell, as the deck (P => lvpwell): marker-covered (foundry) or near the key (PCell)
                (lvpwell & grow(v(dnwpw_key), WELL_DIODE_REACH))
                | v((lvpwell & dnwell) & well_mk),
            ),
            # CONFIDENCE: LOW (anode only when pcmpgr=True)
            # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): diode_dw2ps guard-ring comp is 0.1 wide with contacts outside it.
            diode(
                "diode_dw2ps",  # deck dnwps_{volt}
                ((comp & pplus) & grow(v(dnwps_key), DW_GUARD_REACH)) - dnwell,
                (comp & nplus) & v(dnwps_key),
                # TODO(gflvs): body limited to DW_BODY_REACH from the n+ tap, so large foundry dnwps
                # (5/10 testcases) under-measure area/pj. The whole dnwell would also fire inside dnwpw
                # cells; telling them apart needs a "not interacting lvpwell" op gflvs lacks.
                (dnwell & well_mk) & grow(v(dnwps_key), DW_BODY_REACH),
            ),
        )
    ),
    # CONFIDENCE: LOW (static check only, at la=wa=cw=1)
    # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): sc_diode metal1 straps miss the contacts and the ports are off the terminals.
    # area/pj: the deck's diode is schottky_diode (P) over the cathode n+ comp (N), so area = that n+ comp
    # (matches all 10 foundry sc_diode testcases).
    # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): diode_schematic gives sc_diode area = m*wa*la (anode), the deck the cathode n+ comp.
    diode(
        "sc_diode",
        sc_a,
        sc_key - grow(sc_a, SC_ANODE_GAP),
        (comp & nplus) & sc_key,
    ),
]


def res(body: Region, head: Region, ring_imp: Region) -> DeviceTemplate:
    """Poly/diffusion/well resistor (SPICE r0 r1 bulk); any orientation."""
    heads = (head & grow(body, RES_HEAD_REACH)) - res_mk
    return tpl(
        "res",
        [
            pin("r1/r0", on(metal1, heads)),
            # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): terminal ↔ pin name mismatch: the res PCells draw the bulk ring but
            # register no bulk port or pin, so this terminal has no pin name to follow
            pin("bulk", on(metal1, (comp & ring_imp) & grow(body, RES_RING_REACH))),
        ],
        [
            par("r_length", body, "length"),
            par("r_width", grow(heads, RES_EDGE) & body, "edge_width"),
        ],
    )


def metal_res(metal: Any, marker: Any) -> DeviceTemplate:
    """Metal resistor (SPICE r0 r1) under a metal*_res marker."""
    metal_layer, marker_layer = L(metal), L(marker)
    heads = (metal_layer & grow(marker_layer, METAL_RES_HEAD)) - marker_layer
    return tpl(
        "res",
        [pin("r1/r0", heads)],
        [
            par("r_length", metal_layer & marker_layer, "length"),
            par(
                "r_width",
                grow(heads, RES_EDGE) & (metal_layer & marker_layer),
                "edge_width",
            ),
        ],
    )


poly_body = poly2 & res_mk
# every template is the res pcell (its res_type in the comments): LVS does not tell resistor types apart
RESISTOR_TEMPLATES = [
    # rm1. CONFIDENCE: HIGH
    metal_res(LAYER.metal1, LAYER.metal1_res),
    # rm2. CONFIDENCE: HIGH
    metal_res(LAYER.metal2, LAYER.metal2_res),
    # rm3. CONFIDENCE: HIGH
    metal_res(LAYER.metal3, LAYER.metal3_res),
    # ppolyf_u. CONFIDENCE: HIGH
    res((((poly_body & pplus) & sab) - resistor) - dualgate, poly2, nplus),
    # ppolyf_s. CONFIDENCE: HIGH
    res(((poly_body & pplus) - sab) - resistor, poly2, nplus),
    # npolyf_u. CONFIDENCE: HIGH
    res((((poly_body & nplus) & sab) - resistor) - dualgate, poly2, pplus),
    # npolyf_s. CONFIDENCE: HIGH
    res(((poly_body & nplus) - sab) - resistor, poly2, nplus),
    # ppolyf_u_1k. CONFIDENCE: HIGH
    res(((poly_body & sab) & resistor) - dualgate, poly2, pplus),
    # ppolyf_u_1k_6p0. CONFIDENCE: HIGH
    res(((poly_body & sab) & resistor) & dualgate, poly2, pplus),
    # nplus_u. CONFIDENCE: HIGH
    res((((comp & res_mk) & nplus) & sab) & lvpwell, comp & nplus, pplus),
    # pplus_u. CONFIDENCE: HIGH
    res((((comp & res_mk) & pplus) & sab) & nwell, comp & pplus, nplus),
    # nwell. CONFIDENCE: LOW (blocked: never fires as drawn)
    # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): the nwell resistor PCell draws no res_mk, which the deck needs (nwell & res_mk).
    res(((nwell & res_mk) - comp) - poly2, nwell, pplus),
]

DEVICE_TEMPLATES: list[DeviceTemplate] = [
    *MOSFET_TEMPLATES,
    *MOSCAP_TEMPLATES,
    *MIM_TEMPLATES,
    *DIODE_TEMPLATES,
    *RESISTOR_TEMPLATES,
]

_EXTRACTORS: dict[str, Callable[[Polygons, float], float]] = {
    "sum_y_size": sum_y_size,
    "area": area,
    "perimeter": perimeter,
    "edge_width": edge_width,
}
# the built-in "width" picks the long side edges of long terminals, so widths use these extractors instead
PARAMETER_EXTRACTORS: dict[tuple[str, str], Callable[[Polygons, float], float]] = {
    (t.device_name, p.name): _EXTRACTORS[p.properties["extractor"]]
    for t in DEVICE_TEMPLATES
    for p in t.device_parameter_template
    if p.properties["extractor"] in _EXTRACTORS
}

# routing cells (by pcell name) traced through, never device-extracted
PASSTHROUGH_TEMPLATES: list[DeviceTemplate] = [
    passthrough_template_from_name(name)
    for name in (
        "via_stack",
        "via_generator",
        "straight",
        "bend",
        "bend_s",
        "wire_corner",
        "wire_corner45",
    )
]


# ── Config ──────────────────────────────────────────────────────────
def _blackbox(template: DeviceTemplate) -> DeviceTemplate:
    copy = DeviceTemplate()
    copy.CopyFrom(template)
    copy.properties[DEVICE_TEMPLATE_BLACKBOX_PROPERTY] = "true"
    return copy


def build_lvs_config() -> LvsConfig:
    """LvsConfig from the module flags, read at call time."""
    groups = (
        (ENABLE_MOSFET_TEMPLATES, MOSFET_TEMPLATES),
        (ENABLE_MOSCAP_TEMPLATES, MOSCAP_TEMPLATES),
        (ENABLE_MIM_TEMPLATES, MIM_TEMPLATES),
        (ENABLE_DIODE_TEMPLATES, DIODE_TEMPLATES),
        (ENABLE_RESISTOR_TEMPLATES, RESISTOR_TEMPLATES),
    )
    templates = (
        [t for enabled, group in groups if enabled for t in group]
        if ENABLE_DEVICE_EXTRACTION
        else []
    )
    if not ENABLE_PARAMETER_CHECK:
        templates = [_blackbox(t) for t in templates]
    extraction_layers = frozenset(
        layer
        for t in templates
        for x in (*t.device_terminal_template, *t.device_parameter_template)
        for layer in geometry_computed_layer_leaf_layers(x.computed_layer)
    )
    return LvsConfig(
        device_templates=(*templates, *PASSTHROUGH_TEMPLATES),
        netlist_tracer_config=NetlistTracerConfig(
            layer_connectivity=LAYER_CONNECTIVITY
        ),
        electrical_connectivity_policies=ElectricalConnectivityPolicies(
            # routing metals, contact and vias only: comp/poly2/fusetop are device bodies
            galvanic_layers=frozenset(LAYER_CONNECTIVITY)
            if ENABLE_ELECTRICAL_TRACING
            else frozenset(),
            layer_connectivity=LAYER_CONNECTIVITY,
            pin_layers=PIN_LAYERS if ENABLE_ELECTRICAL_TRACING else (),
        ),
        electrical_device_extraction_config=ElectricalDeviceExtractionConfig(
            galvanic_drawing_layers=extraction_layers,
            parameter_extractors=PARAMETER_EXTRACTORS,
        ),
        parameter_relative_tolerance=PARAMETER_RELATIVE_TOLERANCE,
        run_mode=LvsRunMode.LVS_RUN_MODE_HIERARCHICAL
        if HIERARCHICAL_RUN
        else LvsRunMode.LVS_RUN_MODE_FLAT,
    )


DEFAULT_LVS_CONFIG = build_lvs_config()
