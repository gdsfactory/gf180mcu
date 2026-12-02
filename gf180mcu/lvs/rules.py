"""gflvs LVS rules for gf180mcu: layers, tracer connectivity, device templates and run config.

Usage::

    import gflvs
    from gf180mcu.lvs.rules import DEFAULT_LVS_CONFIG

    clean, extracted, l2n, report = gflvs.lvs(
        reference_netlist, gdstk_library, DEFAULT_LVS_CONFIG, topcell=component.name
    )

An empty topcell picks gdsfactory's `$$$CONTEXT_INFO$$$` cell (doplaydo/gflvs#137), so pass it.

Flip the flags below and call `build_lvs_config()` for a variant config.

Targets the gflvs `dev` API (`gflvs.gflvs_refactor`: `LvsConfig`, `NetlistTracerConfig`,
`ElectricalDeviceExtractionConfig`; protos from `gflvs.gflvs_schema`). gflvs extracts a device only from a
cell's own polygons, so every device PCell must be flat (cap_mim, the diodes and sc_diode call `c.flatten()`).
Templates come from the verified swarm report `templates-gf180mcu.md`.
"""

from __future__ import annotations

from gflvs import (
    ElectricalDeviceExtractionConfig,
    LvsConfig,
    NetlistTracerConfig,
    capacitor,
    device_template,
    diode,
    electrical_pin,
    grow,
    layer,
    layer_connectivity,
    mosfet,
    on_routing_layer,
    parameter,
    resistor,
    template_layers,
)
from gflvs.gflvs_schema import DeviceTemplate, LayerOperation, LayerRef, LvsRunMode

from gf180mcu.layers import LAYER

# ── Flags ───────────────────────────────────────────────────────────
ENABLE_ELECTRICAL_TRACING = (
    True  # trace metal/via nets; False → tracer galvanic layers empty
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
HIERARCHICAL_RUN = False  # True → LVS_RUN_MODE_HIERARCHICAL, else FLAT
VERBOSE = False  # True → LvsConfig.verbose=1
PARAMETER_RELATIVE_TOLERANCE = 1e-3  # relative tolerance for parameter comparison

LayerKey = tuple[int, int]
Region = LayerRef | LayerOperation

# ── Layers ──────────────────────────────────────────────────────────
comp, poly2, metal1, metal2, metal3 = (
    layer(LAYER.comp),
    layer(LAYER.poly2),
    layer(LAYER.metal1),
    layer(LAYER.metal2),
    layer(LAYER.metal3),
)
nplus, pplus, nwell, lvpwell, dnwell = (
    layer(LAYER.nplus),
    layer(LAYER.pplus),
    layer(LAYER.nwell),
    layer(LAYER.lvpwell),
    layer(LAYER.dnwell),
)
dualgate, nat, sab, res_mk, resistor_marker = (
    layer(LAYER.dualgate),
    layer(LAYER.nat),
    layer(LAYER.sab),
    layer(LAYER.res_mk),
    layer(LAYER.resistor),
)
diode_mk, mos_cap_mk, cap_mk, fusetop = (
    layer(LAYER.diode_mk),
    layer(LAYER.mos_cap_mk),
    layer(LAYER.cap_mk),
    layer(LAYER.fusetop),
)
schottky, v5_xtor, contact = (
    layer(LAYER.schottky_diode),
    layer(LAYER.v5_xtor),
    layer(LAYER.contact),
)
# deck/foundry well diodes are marked with well_diode_mk; our PCells draw diode_mk instead (P2 below)
well_mk = diode_mk | layer(LAYER.well_diode_mk)

MARKER_LAYERS: frozenset[LayerKey] = frozenset(
    (marker.layer, marker.datatype)
    for marker in (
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
)  # add_electrical_pins draws no pin geometry, so no pin layers here
NO_MARKER_TEMPLATES: frozenset[str] = frozenset(
    {
        "nmos_3p3",  # 3.3 V MOS has no recognition layer (dualgate/nat only mark 6 V/native); gated on poly2&comp
        "pmos_3p3",  # same
    }
)

# Grow distances (µm). ponytail: tuned on PCell geometry; re-measure if PCell rules change
GATE_REACH = 1.0  # gate → its poly2 and contacted metal1 gate pads
MOS_REACH = 1.0  # gate → the bulk tap under its rail (the MOS reach region)
SD_REACH = 2.0  # gate → S/D comp
TAP_REACH = 3.0  # gate → bulk tap comp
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
METAL_RES_HEAD = 0.5  # metal*_res marker → metal head beyond it

# Tracer connectivity. The PDK has no Python `connectivity`; chains come from the gf180mcu KLayout LVS deck
# (gf180mcu.lvs:1061-1084, 1256-1266).
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): gf180mcu PDK lacks a Python `connectivity` list.
LAYER_CONNECTIVITY: dict[LayerKey, list[LayerKey]] = layer_connectivity(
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


# ── Templates ───────────────────────────────────────────────────────
# python precedence: `-` binds tighter than `&`, `&` tighter than `|`: every step is parenthesised
# Terminal names are the PCell logical pin names (Drain, Gate, ...; the pins group indexed Drain_k ports).


def mos(name: str, gate: Region, sd_imp: Region, tap_imp: Region) -> DeviceTemplate:
    """MOSFET (SPICE D G S B); w = w_gate*nf, Drain/Source alternate left to right (Drain_0 leftmost)."""
    # well-aware: an nmos's S/D and tap lie outside nwell, a pmos's inside, so a compact layout never lets one
    # transistor take the other's diffusion
    in_well = (
        (lambda region: region - nwell)
        if name.startswith("n")
        else (lambda region: region & nwell)
    )
    sd = ((comp & in_well(sd_imp)) & grow(gate, SD_REACH)) - poly2
    tap = (comp & in_well(tap_imp)) & grow(gate, TAP_REACH)
    # PEX prices a contact by the implant under it (gf180mcu/pex/rules.py contacts)
    sd_landing, tap_landing = (
        ("Nplus", "Pplus")
        if name.startswith("n")
        else ("Pplus", "Nplus")  # nmos_*, pmos_*
    )
    return mosfet(
        name,
        gate,
        electrical_pin("Drain/Source", on_routing_layer(metal1, sd), sd_landing),
        # contacted metal1 gate pads only: metal1 merely crossing poly (rails, straps) must not join Gate.
        # TODO(gflvs): a gate contacted only on poly2 gets no Gate (poly2 isn't traced; verify R2).
        electrical_pin(
            "Gate", ((metal1 & contact) & poly2) & grow(gate, GATE_REACH), "Poly2"
        ),
        # TODO(gflvs): Bulk is a tap within TAP_REACH only; substrate/well bulk isn't modelled (verify R3).
        electrical_pin("Bulk", on_routing_layer(metal1, tap), tap_landing),
        reach_um=MOS_REACH,
    )


ngate = (((poly2 & comp) & nplus) - nwell) - mos_cap_mk
pgate = (((poly2 & comp) & pplus) & nwell) - mos_cap_mk
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): nfet/pfet with nf>1 don't strap their D/S/G fingers (KLayout sees nf chained devices).
MOSFET_TEMPLATES = [
    # CONFIDENCE: HIGH
    mos("nmos_3p3", ((ngate - dualgate) - nat) - v5_xtor, nplus, pplus),
    # CONFIDENCE: MEDIUM (deck/foundry 5 V std cells only; no 5 V PCell)
    mos("nmos_5p0", ((ngate & dualgate) & v5_xtor) - nat, nplus, pplus),
    # CONFIDENCE: HIGH
    mos("nmos_6p0", ((ngate & dualgate) - nat) - v5_xtor, nplus, pplus),
    # CONFIDENCE: HIGH
    mos("pmos_3p3", (pgate - dualgate) - v5_xtor, pplus, nplus),
    # CONFIDENCE: MEDIUM (deck/foundry 5 V std cells only; no 5 V PCell)
    mos("pmos_5p0", (pgate & dualgate) & v5_xtor, pplus, nplus),
    # CONFIDENCE: HIGH
    mos("pmos_6p0", (pgate & dualgate) - v5_xtor, pplus, nplus),
    # CONFIDENCE: HIGH
    mos(
        "nmos_6p0_nat",
        ((ngate & nat) & dualgate) - v5_xtor,
        nplus,
        pplus,
    ),
]


def moscap(name: str, body: Region, imp: Region) -> DeviceTemplate:
    """MOS capacitor (SPICE gate source_drain); S/D (or tap) comp carries the gate implant in every deck variant."""
    sd = ((comp & imp) & grow(body, MOSCAP_REACH)) - poly2
    return device_template(
        name,
        [
            electrical_pin(
                "gate", ((metal1 & contact) & poly2) & grow(body, MOSCAP_REACH)
            ),
            electrical_pin("source_drain", on_routing_layer(metal1, sd)),
        ],
        [
            parameter(
                "c_length", poly2 & grow(body, MOSCAP_REACH), "bounding_box_width"
            ),
            parameter("c_width", body, "bounding_box_length"),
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
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("nmoscap_3p3", ((mc_n & lvpwell) - nwell) - dualgate, nplus),
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("nmoscap_6p0", ((mc_n & lvpwell) - nwell) & dualgate, nplus),
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("pmoscap_3p3", (mc_p & nwell) - dualgate, pplus),
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("pmoscap_6p0", (mc_p & nwell) & dualgate, pplus),
    # CONFIDENCE: LOW (the 3.3 V PCell has no comp, see TODO)
    moscap("nmoscap_3p3_b", (mc_n & nwell) - dualgate, nplus),
    # CONFIDENCE: HIGH for lc >= 0.36
    moscap("nmoscap_6p0_b", (mc_n & nwell) & dualgate, nplus),
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("pmoscap_3p3_b", (mc_p - nwell) - dualgate, pplus),
    # CONFIDENCE: MEDIUM (foundry cells; no PCell draws it)
    moscap("pmoscap_6p0_b", (mc_p - nwell) & dualgate, pplus),
]

# CONFIDENCE: MEDIUM (verified only after flattening)
# TODO(https://github.com/gdsfactory/gf180mcu/issues/204): cap_mim has no metal2 bottom plate under fusetop, the bottom port sits in that hole,
# and MIM-B is not implemented.
MIM_TEMPLATES = [
    capacitor(
        "mim_single_2p0fF",  # deck name (mim_option A, mim_cap 2); PCell model is mim_2p0fF
        fusetop & cap_mk,
        electrical_pin("top", (metal3 & fusetop) & cap_mk),
        electrical_pin("bottom", metal2 & grow(cap_mk, MIM_BOTTOM_REACH)),
        sizes=(("c_length", "bounding_box_length"), ("c_width", "bounding_box_width")),
    )
]


def metal1_diode(
    name: str, anode: Region, cathode: Region, body: Region
) -> DeviceTemplate:
    """Diode (SPICE anode cathode) with both pins keyed on metal1; area in µm², pj in µm on *body*."""
    return diode(
        name,
        body,
        electrical_pin("anode", on_routing_layer(metal1, anode)),
        electrical_pin("cathode", on_routing_layer(metal1, cathode)),
    )


def tap_to(tap: Region, well: Region) -> LayerOperation:
    """Tap grown to the well edge, so the tap and body bboxes touch."""
    return grow(tap, TAP_TO_WELL) - well


def lv(x: Region) -> LayerOperation:
    """3.3 V variant: outside dualgate."""
    return x - dualgate


def hv(x: Region) -> LayerOperation:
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
    metal1_diode(
        "np_3p3",
        ((comp & pplus) & grow(np_k - dualgate, DIODE_TAP_REACH)) - nwell,
        np_k - dualgate,
        np_k - dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    metal1_diode(
        "np_6p0",
        ((comp & pplus) & grow(np_k & dualgate, DIODE_TAP_REACH)) - nwell,
        np_k & dualgate,
        np_k & dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    metal1_diode(
        "pn_3p3",
        pn_a - dualgate,
        ((comp & nplus) & nwell) & grow(pn_a - dualgate, DIODE_TAP_REACH),
        pn_a - dualgate,
    ),
    # CONFIDENCE: HIGH (flattened PCell)
    metal1_diode(
        "pn_6p0",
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
            metal1_diode(
                f"nwp_{volt}",
                tap_to(
                    ((comp & pplus) & grow(v(nwp_key), WELL_DIODE_REACH)) - nwell, nwell
                ),
                ((comp & nplus) & nwell) & grow(v(nwp_key), WELL_DIODE_REACH),
                nwell & grow(v(nwp_key), WELL_DIODE_REACH),
            ),
            # CONFIDENCE: MEDIUM (no metal1 at the ports: comp+implant+well only)
            metal1_diode(
                f"dnwpw_{volt}",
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
            metal1_diode(
                f"dnwps_{volt}",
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
    metal1_diode(
        "sc_diode",
        sc_a,
        sc_key - grow(sc_a, SC_ANODE_GAP),
        (comp & nplus) & sc_key,
    ),
]


def res(name: str, body: Region, head: Region, ring_imp: Region) -> DeviceTemplate:
    """Poly/diffusion/well resistor (SPICE r0 r1 bulk); any orientation."""
    heads = (head & grow(body, RES_HEAD_REACH)) - res_mk
    return resistor(
        name,
        body,
        electrical_pin("r1/r0", on_routing_layer(metal1, heads)),
        # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): terminal ↔ pin name mismatch: the res PCells draw the bulk ring but
        # register no bulk port or pin, so this terminal has no pin name to follow
        electrical_pin(
            "bulk",
            on_routing_layer(metal1, (comp & ring_imp) & grow(body, RES_RING_REACH)),
        ),
        sizes=(("r_width", "width"), ("r_length", "length")),
    )


def metal_res(name: str, metal: object, marker: object) -> DeviceTemplate:
    """Metal resistor (SPICE r0 r1) under a metal*_res marker."""
    metal_layer, marker_layer = layer(metal), layer(marker)
    heads = (metal_layer & grow(marker_layer, METAL_RES_HEAD)) - marker_layer
    return resistor(
        name,
        metal_layer & marker_layer,
        electrical_pin("r1/r0", heads),
        sizes=(("r_width", "width"), ("r_length", "length")),
    )


poly_body = poly2 & res_mk
RESISTOR_TEMPLATES = [
    # CONFIDENCE: HIGH
    metal_res("rm1", LAYER.metal1, LAYER.metal1_res),
    # CONFIDENCE: HIGH
    metal_res("rm2", LAYER.metal2, LAYER.metal2_res),
    # CONFIDENCE: HIGH
    metal_res("rm3", LAYER.metal3, LAYER.metal3_res),
    # CONFIDENCE: HIGH
    res(
        "ppolyf_u",
        (((poly_body & pplus) & sab) - resistor_marker) - dualgate,
        poly2,
        nplus,
    ),
    # CONFIDENCE: HIGH
    res("ppolyf_s", ((poly_body & pplus) - sab) - resistor_marker, poly2, nplus),
    # CONFIDENCE: HIGH
    res(
        "npolyf_u",
        (((poly_body & nplus) & sab) - resistor_marker) - dualgate,
        poly2,
        pplus,
    ),
    # CONFIDENCE: HIGH
    res("npolyf_s", ((poly_body & nplus) - sab) - resistor_marker, poly2, nplus),
    # CONFIDENCE: HIGH
    res("ppolyf_u_1k", ((poly_body & sab) & resistor_marker) - dualgate, poly2, pplus),
    # CONFIDENCE: HIGH
    res(
        "ppolyf_u_1k_6p0",
        ((poly_body & sab) & resistor_marker) & dualgate,
        poly2,
        pplus,
    ),
    # CONFIDENCE: HIGH
    res("nplus_u", (((comp & res_mk) & nplus) & sab) & lvpwell, comp & nplus, pplus),
    # CONFIDENCE: HIGH
    res("pplus_u", (((comp & res_mk) & pplus) & sab) & nwell, comp & pplus, nplus),
    # CONFIDENCE: LOW (blocked: never fires as drawn)
    # TODO(https://github.com/gdsfactory/gf180mcu/issues/204): the nwell resistor PCell draws no res_mk, which the deck needs (nwell & res_mk).
    res("nwell", ((nwell & res_mk) - comp) - poly2, nwell, pplus),
]

DEVICE_TEMPLATES: list[DeviceTemplate] = [
    *MOSFET_TEMPLATES,
    *MOSCAP_TEMPLATES,
    *MIM_TEMPLATES,
    *DIODE_TEMPLATES,
    *RESISTOR_TEMPLATES,
]

# lowercase cell-name prefixes traced through, never device-extracted (gflvs default; no straight_heater here)
PASSTHROUGH_DEVICE_CLASS_NAMES: tuple[str, ...] = ("via", "straight", "bend")


# ── Config ──────────────────────────────────────────────────────────
def _blackbox(template: DeviceTemplate) -> DeviceTemplate:
    copy = DeviceTemplate()
    copy.CopyFrom(template)
    copy.properties["blackbox"] = "true"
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
    return LvsConfig(
        device_templates=templates,
        netlist_tracer_config=NetlistTracerConfig(
            layer_connectivity=LAYER_CONNECTIVITY,
            # routing metals, contact and vias only: comp/poly2/fusetop are device bodies
            galvanic_drawing_layers=frozenset(LAYER_CONNECTIVITY)
            if ENABLE_ELECTRICAL_TRACING
            else frozenset(),
            passthrough_device_class_names=PASSTHROUGH_DEVICE_CLASS_NAMES,
        ),
        electrical_device_extraction_config=ElectricalDeviceExtractionConfig(
            galvanic_drawing_layers=template_layers(templates),
        ),
        parameter_relative_tolerance=PARAMETER_RELATIVE_TOLERANCE,
        run_mode=LvsRunMode.LVS_RUN_MODE_HIERARCHICAL
        if HIERARCHICAL_RUN
        else LvsRunMode.LVS_RUN_MODE_FLAT,
        verbose=int(VERBOSE),
    )


DEFAULT_LVS_CONFIG = build_lvs_config()
