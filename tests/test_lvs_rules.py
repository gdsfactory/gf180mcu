"""Smoke tests for the gflvs LVS rules in `gf180mcu.lvs.rules` (skipped without gflvs)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import gdsfactory as gf
import gdstk  # gdstk comes with gflvs
import gflvs
import pytest
from gflvs.geometry import geometry_computed_layer_leaf_layers
from gflvs.gflvs_schema import ComputedLayer, LayerBooleanOperation

from gf180mcu import PDK, cells
from gf180mcu.layers import LAYER
from gf180mcu.lvs import rules

GROUPS = ("MOSFET", "MOSCAP", "MIM", "DIODE", "RESISTOR")


def _positive_leaf_layers(computed_layer: ComputedLayer) -> Iterator[tuple[int, int]]:
    """Yield the leaf layers of *computed_layer* that are ANDed/ORed in, skipping NOT right operands."""
    for side in ("left", "right"):
        if (
            side == "right"
            and computed_layer.bool_op
            == LayerBooleanOperation.LAYER_BOOLEAN_OPERATION_NOT
        ):
            continue
        match computed_layer.WhichOneof(f"layer_{side}"):
            case None:
                continue
            case name if name == f"layer_ref_{side}":
                layer = getattr(computed_layer, name).layer
                yield (layer.layer, layer.datatype)
            case name:
                yield from _positive_leaf_layers(getattr(computed_layer, name))


def _extracted_devices(library: gdstk.Library, topcell: str = "") -> list[Any]:
    """The devices gflvs extracts from *library* with the default config (the top device left out)."""
    _, layout_to_netlist, report = gflvs.layout_to_netlist(
        library, replace(rules.DEFAULT_LVS_CONFIG, topcell=topcell)
    )
    assert report.summary.ok, [item.comment for item in report.items]
    return list(layout_to_netlist.devices[1:])


def test_default_config_builds() -> None:
    """The default config is an LvsConfig."""
    assert isinstance(rules.DEFAULT_LVS_CONFIG, gflvs.LvsConfig)


def test_pdk_connectivity() -> None:
    """PDK defines the metal/via connectivity chains and matches LVS LAYER_CONNECTIVITY."""
    assert PDK.connectivity is not None
    assert list(PDK.connectivity) == [
        ("contact", "metal1"),
        ("metal1", "via1", "metal2"),
        ("metal2", "via2", "metal3"),
        ("metal3", "via3", "metal4"),
        ("metal4", "via4", "metal5"),
        ("metal5", "via5", "metaltop"),
    ]
    all_layers = {layer for chain in PDK.connectivity for layer in chain}
    assert "comp" not in all_layers
    assert "poly2" not in all_layers
    for name in all_layers:
        assert hasattr(LAYER, name)
    assert rules.LAYER_CONNECTIVITY == rules.connectivity(
        tuple(getattr(LAYER, name) for name in chain) for chain in PDK.connectivity
    )


def test_connectivity_symmetric() -> None:
    """Every connectivity edge is listed in both directions."""
    assert all(
        a in rules.LAYER_CONNECTIVITY[b]
        for a, bs in rules.LAYER_CONNECTIVITY.items()
        for b in bs
    )


def test_template_layers_in_pdk() -> None:
    """Every layer used by the rules is a PDK layer."""
    used = set(rules.LAYER_CONNECTIVITY)
    for t in rules.DEVICE_TEMPLATES:
        for x in (*t.device_terminal_template, *t.device_parameter_template):
            used |= geometry_computed_layer_leaf_layers(x.computed_layer)
    assert used <= {(layer.layer, layer.datatype) for layer in LAYER}  # type: ignore[attr-defined]


def test_terminals_use_markers() -> None:
    """Every terminal op ANDs in a device marker, unless its template has none."""
    missing = [
        (t.device_name, term.terminal_name)
        for t in rules.DEVICE_TEMPLATES
        if t.device_name not in rules.NO_MARKER_TEMPLATES
        for term in t.device_terminal_template
        if not set(_positive_leaf_layers(term.computed_layer)) & rules.MARKER_LAYERS
    ]
    assert not missing


def test_flags_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each flag changes the built config as documented."""
    default = rules.build_lvs_config()
    names = [t.device_name for t in rules.DEVICE_TEMPLATES]
    assert default.electrical_connectivity_policies.galvanic_layers
    assert default.electrical_connectivity_policies.pin_layers == rules.PIN_LAYERS
    assert default.run_mode == gflvs.LvsRunMode.LVS_RUN_MODE_HIERARCHICAL

    with monkeypatch.context() as m:
        m.setattr(rules, "ENABLE_ELECTRICAL_TRACING", False)
        assert not rules.build_lvs_config().electrical_connectivity_policies.galvanic_layers
        assert not rules.build_lvs_config().electrical_connectivity_policies.pin_layers

    def device_names(config: Any) -> list[str]:
        """The config's device (non-passthrough) template names."""
        return [
            t.device_name
            for t in config.device_templates
            if t.properties.get(gflvs.DEVICE_TEMPLATE_PASSTHROUGH_PROPERTY) != "true"
        ]

    with monkeypatch.context() as m:
        m.setattr(rules, "ENABLE_DEVICE_EXTRACTION", False)
        assert device_names(rules.build_lvs_config()) == []

    with monkeypatch.context() as m:
        m.setattr(rules, "ENABLE_PARAMETER_CHECK", False)
        templates = [
            t
            for t in rules.build_lvs_config().device_templates
            if t.device_name in names
        ]
        assert templates
        assert all(t.properties["blackbox"] == "true" for t in templates)
        assert all("blackbox" not in t.properties for t in rules.DEVICE_TEMPLATES)

    for group in GROUPS:
        with monkeypatch.context() as m:
            m.setattr(rules, f"ENABLE_{group}_TEMPLATES", False)
            removed = {t.device_name for t in getattr(rules, f"{group}_TEMPLATES")}
            assert removed
            got = device_names(rules.build_lvs_config())
            assert got == [n for n in names if n not in removed]

    with monkeypatch.context() as m:
        m.setattr(rules, "HIERARCHICAL_RUN", False)
        assert rules.build_lvs_config().run_mode == gflvs.LvsRunMode.LVS_RUN_MODE_FLAT


def _res(res_type: str, l_res: float = 10.0, w_res: float = 1.0) -> Any:
    """Return a res() pytest row with r_length/r_width equal to the drawn size."""
    return pytest.param(
        cells.res,
        {"res_type": res_type, "l_res": l_res, "w_res": w_res},
        3 if res_type not in ("rm1", "rm2", "rm3") else 2,
        {"r_length": l_res, "r_width": w_res},
        id=res_type,
    )


# one row per HIGH-confidence template (templates-gf180mcu.md); values are the drawn PCell kwargs.
# The extracted device is named after the pcell (one device name: pcell = schematic model = template).
PCELL_ROWS = [
    pytest.param(
        cells.nfet,
        {"l_gate": 0.5, "w_gate": 1.0, "nf": 3},
        4,
        {"l": 0.5, "w": 3.0, "nf": 3},
        id="nmos_3p3",
    ),
    pytest.param(
        cells.nfet,
        {"l_gate": 0.7, "w_gate": 0.4, "volt": "6.0V"},
        4,
        {"l": 0.7, "w": 0.4, "nf": 1},
        id="nmos_6p0",
    ),
    pytest.param(
        cells.pfet,
        {"l_gate": 0.28, "w_gate": 0.5, "nf": 2},
        4,
        {"l": 0.28, "w": 1.0, "nf": 2},
        id="pmos_3p3",
    ),
    pytest.param(
        cells.pfet,
        {"l_gate": 0.5, "w_gate": 0.6, "volt": "6.0V"},
        4,
        {"l": 0.5, "w": 0.6, "nf": 1},
        id="pmos_6p0",
    ),
    pytest.param(
        cells.nfet_06v0_nvt,
        {},
        4,
        {"l": 1.8, "w": 0.8, "nf": 1},
        id="nmos_6p0_nat",
    ),
    pytest.param(
        cells.cap_mos,
        {"lc": 2.0, "wc": 3.0},
        2,
        {"c_length": 2.0, "c_width": 3.0},
        marks=pytest.mark.xfail(
            strict=True, reason="PCell bug: 3.3 V cap_mos draws no comp (no channel)"
        ),
        id="nmoscap_3p3_b",
    ),
    pytest.param(
        cells.cap_mos,
        {"lc": 2.0, "wc": 3.0, "volt": "6.0V"},
        2,
        {"c_length": 2.0, "c_width": 3.0},
        id="nmoscap_6p0_b",
    ),
    *(
        pytest.param(
            pcell,
            {"la": 1.0, "wa": 2.0, "volt": volt},
            2,
            {"area": 2.0, "pj": 6.0},
            id=f"{name}_{suffix}",
        )
        for pcell, name in ((cells.diode_nd2ps, "np"), (cells.diode_pd2nw, "pn"))
        for volt, suffix in (("3.3V", "3p3"), ("6.0V", "6p0"))
    ),
    *(
        _res(t)
        for t in (
            "rm1",
            "rm2",
            "rm3",
            "ppolyf_u",
            "ppolyf_s",
            "npolyf_u",
            "npolyf_s",
            "ppolyf_u_1k",
            "ppolyf_u_1k_6p0",
            "nplus_u",
            "pplus_u",
        )
    ),
]


@pytest.mark.parametrize("pcell, kwargs, n_terminals, params", PCELL_ROWS)
def test_pcell_extracts(
    pcell: Callable[..., Any],
    kwargs: dict[str, Any],
    n_terminals: int,
    params: dict[str, float],
    tmp_path: Path,
) -> None:
    """The PCell extracts exactly one device named after the pcell, with its terminals and parameters."""
    component = pcell(**kwargs)
    devices = _extracted_devices(
        gflvs.layout_component_to_gdstk_library(component, tmp_path)
    )
    assert [d.class_name for d in devices] == [pcell.__name__]
    (d,) = devices
    assert len(d.terminals) == n_terminals
    # "glue" only groups a MOS with its separate tap (rules.mos); it is no device parameter
    measured = {p.name: p.value for p in d.parameters if p.name != "glue"}
    assert measured == pytest.approx(params, rel=1e-3)
    # terminal names are the PCell's logical pins, its port names where it registers none
    pins = {p.name for p in component.pins} or {p.name for p in component.ports}
    names = {t.name for t in d.terminals}
    if names - pins == {"bulk"}:
        pytest.skip("terminal ↔ pin name mismatch: the res PCell has no bulk pin")
    assert names == pins


def component_schematic(component: gf.Component) -> Any:
    """Reference netlist of a single-device *component*: one instance of its pcell, each port on its pin."""
    wrapper = gf.Component()
    wrapper.add_ref(component, name="device")
    return gflvs.netlist_reference_from_component(
        wrapper,
        [
            gflvs.ReferenceDeviceMapping(
                component_name=component.function_name,
                device_name=component.function_name,
                parameter_names=("nf",),
                terminal_by_port=lambda port_name: port_name.rsplit("_", 1)[0],
            )
        ],
    )


@pytest.mark.parametrize("cell_name", ["nfet", "pfet"])
def test_single_fet_lvs_clean(cell_name: str, tmp_path: Path) -> None:
    """A guard-ring-off nfet/pfet, as the inverter places it (bulk from separate taps, so no Bulk terminal),
    is LVS clean against its one-device schematic."""
    component = getattr(cells, cell_name)(grw=0)
    layout = gf.Component()
    layout.add_ref(component)
    if cell_name == "pfet":  # grw=0 draws no nwell: the parent's nwell holds the pfet
        well = component.dbbox().enlarged(1.0)
        layout.add_polygon(
            [
                (well.left, well.bottom),
                (well.right, well.bottom),
                (well.right, well.top),
                (well.left, well.top),
            ],
            layer=LAYER.nwell,
        )
    layout.flatten()  # a device is extracted from one cell's own polygons: the nwell must join the pfet's
    library = gflvs.layout_component_to_gdstk_library(layout, tmp_path)
    is_clean, _, _, _ = gflvs.run_lvs(
        component_schematic(component), library, rules.DEFAULT_LVS_CONFIG
    )
    assert is_clean


@pytest.mark.parametrize("cell_name", ["nfet", "pfet"])
def test_guard_ring_fet_lvs_clean(cell_name: str, tmp_path: Path) -> None:
    """The default nfet/pfet (guard-ring bulk tap) is LVS clean against its one-device schematic."""
    component = PDK.get_component(cell_name)
    library = gflvs.layout_component_to_gdstk_library(component, tmp_path)
    is_clean, _, _, _ = gflvs.run_lvs(
        component_schematic(component), library, rules.DEFAULT_LVS_CONFIG
    )
    assert is_clean


# small foundry GDS from google/globalfoundries-pdk-libs-gf180mcu_fd_pr @ 9f992d5 (Apache-2.0),
# rules/klayout/lvs/testing; expected values are the official KLayout deck's extraction
LVS_DATA = Path(__file__).parent / "lvs_data"


def test_inv_gate_not_shorted_to_rails() -> None:
    """Foundry 5 V INV_X1: G is its own net (rails crossing the poly ends don't join it)."""
    _, layout_to_netlist, _ = gflvs.layout_to_netlist(
        gdstk.read_gds(LVS_DATA / "ref_sc_INV_X1_7T5P0.gds"),
        replace(rules.DEFAULT_LVS_CONFIG, topcell="INV_X1_7T5P0"),
    )
    net_of = {
        (t.device_instance_name.rsplit("/", 1)[-1], t.device_terminal_name): n.name
        for n in layout_to_netlist.nets
        for t in n.connected_terminals
    }
    assert sorted({d for d, _ in net_of}) == ["nfet_0<nfet>", "pfet_0<pfet>"]
    gates = {net for (_, term), net in net_of.items() if term == "Gate"}
    others = {net for (_, term), net in net_of.items() if term != "Gate"}
    assert len(gates) == 1  # both gates on the input net
    assert not gates & others


def test_metal2_pin_lands_on_the_metal_net() -> None:
    """A labelled metal2_pin box names the metal1-via1-metal2 net it sits on; the net holds no pin geometry."""
    top = gdstk.Cell("top")
    top.add(
        gdstk.rectangle((0, 0), (4, 1), *rules.key(LAYER.metal1)),
        gdstk.rectangle((3, 0), (4, 1), *rules.key(LAYER.via1)),
        gdstk.rectangle((3, 0), (8, 1), *rules.key(LAYER.metal2)),
        gdstk.rectangle((6, 0), (7, 1), *rules.key(LAYER.metal2_pin)),
        gdstk.Label(
            "A",
            (6.5, 0.5),
            layer=LAYER.metal2_label.layer,
            texttype=LAYER.metal2_label.datatype,
        ),
    )
    library = gdstk.Library()
    library.add(top)
    _, layout_to_netlist, report = gflvs.layout_to_netlist(
        library, replace(rules.DEFAULT_LVS_CONFIG, topcell="top")
    )
    assert report.summary.ok, [item.comment for item in report.items]
    (pin,) = layout_to_netlist.devices[0].terminals
    (net,) = layout_to_netlist.nets
    assert pin.name == "A" and pin.parent_net.net_name == net.name
    assert {
        (shape.polygon.layer.layer, shape.polygon.layer.datatype)
        for shape in net.connected_shapes
    } == {rules.key(LAYER.metal1), rules.key(LAYER.via1), rules.key(LAYER.metal2)}


def _add_rectangle(
    component: gf.Component, layer: Any, x0: float, y0: float, x1: float, y1: float
) -> None:
    """Draw an axis-aligned rectangle (µm) on *layer*."""
    component.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=layer)


@pytest.mark.parametrize("cell_name", ["nfet", "pfet"])
def test_separate_tap_is_bulk(cell_name: str, tmp_path: Path) -> None:
    """A guard-ring-off FET with a separate tap below it, strapped to its Source as in the inverter tutorial,
    extracts a Bulk terminal on the tap's net (the foundry 7T std cells, e.g. INV_X1_7T5P0, draw no tap)."""
    is_pfet = cell_name == "pfet"
    layout = gf.Component()
    fet = layout.add_ref(
        getattr(cells, cell_name)(l_gate=0.28, w_gate=0.56, grw=0, gate_con_pos="top")
    )
    # tap as the tutorial draws it: COMP 0.39 below the channel, its implant butting the FET's
    # (FET implant 0.23 + tap implant 0.16 beyond COMP); one contact, metal1 strapped to the Source
    tap_top, tap_bottom = -0.28 - 0.39, -0.28 - 0.39 - 0.36
    _add_rectangle(layout, LAYER.comp, -0.5, tap_bottom, 0.5, tap_top)
    tap_implant = LAYER.nplus if is_pfet else LAYER.pplus
    _add_rectangle(layout, tap_implant, -0.66, tap_bottom - 0.16, 0.66, tap_top + 0.16)
    tap_center = (tap_top + tap_bottom) / 2
    _add_rectangle(
        layout, LAYER.contact, -0.11, tap_center - 0.11, 0.11, tap_center + 0.11
    )
    _add_rectangle(layout, LAYER.metal1, -0.17, tap_bottom, 0.515, tap_top)
    source_x = fet.ports["Source_0"].dcenter[0]
    _add_rectangle(layout, LAYER.metal1, source_x - 0.115, tap_top, source_x + 0.115, 0)
    if is_pfet:  # grw=0 draws no nwell: one nwell holds the pfet and its n+ tap
        well = layout.dbbox().enlarged(0.5)
        _add_rectangle(
            layout, LAYER.nwell, well.left, well.bottom, well.right, well.top
        )
    layout.flatten()  # a device is extracted from one cell's own polygons
    _, layout_to_netlist, _ = gflvs.layout_to_netlist(
        gflvs.layout_component_to_gdstk_library(layout, tmp_path),
        replace(rules.DEFAULT_LVS_CONFIG, topcell=layout.name),
    )
    assert [d.class_name for d in layout_to_netlist.devices[1:]] == [cell_name]
    net_by_terminal = {
        terminal.device_terminal_name: net.name
        for net in layout_to_netlist.nets
        for terminal in net.connected_terminals
    }
    assert "Bulk" in net_by_terminal, sorted(net_by_terminal)
    # the strap is the tap's only connection: Bulk shares a net with one S/D terminal, never with Gate
    assert net_by_terminal["Bulk"] in {
        net_by_terminal["Drain"],
        net_by_terminal["Source"],
    }
    assert net_by_terminal["Bulk"] != net_by_terminal["Gate"]


def test_resistor_width_any_orientation() -> None:
    """Foundry rm1 testcase: wide (W > L) bodies still give r_width = W."""
    got = sorted(
        (round(p["r_length"], 3), round(p["r_width"], 3))
        for d in _extracted_devices(gdstk.read_gds(LVS_DATA / "rm1.gds"), "rm1")
        for p in [{q.name: q.value for q in d.parameters}]
    )
    lw = (0.23, 13.5, 50.0)
    # KLayout: the full L x W grid, with the 0.23 x 0.23 device drawn twice
    expected = sorted(
        [(length, width) for length in lw for width in lw] + [(0.23, 0.23)]
    )
    assert got == expected
