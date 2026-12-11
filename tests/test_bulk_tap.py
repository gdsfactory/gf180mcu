"""Tests for the bulk_tap PCell: geometry follows the DRC rules it is built from."""

import json
import os
import subprocess
from pathlib import Path

import gdsfactory as gf
import pytest

import klayout.db as kdb
from gf180mcu.cells.bulk_tap import GF180_BULK_TAP_RULES, bulk_tap
from gf180mcu.layers import layer

DRCTESTING = Path(
    os.environ.get(
        "DRCTESTING_PROJECT", Path.home() / "Documents/GF_Software/drctesting"
    )
)
RUN_DRCGEN = Path(__file__).parents[1] / "notebooks" / "run_drcgen.py"


def region(c: gf.Component, layer_name: str) -> kdb.Region:
    return kdb.Region(c.begin_shapes_rec(c.kcl.layer(*layer[layer_name]))).merged()


def enclosed(inner: kdb.Region, outer: kdb.Region, enclosure_um: float) -> bool:
    return (inner.sized(round(enclosure_um * 1000)) - outer).is_empty()


def test_bulk_tap_has_bulk_port() -> None:
    port = bulk_tap()["BULK"]
    assert port.port_type == "electrical"
    assert port.layer == gf.get_layer(layer["metal1"])


@pytest.mark.parametrize("doping", ["n", "p"])
def test_bulk_tap_enclosures(doping: str) -> None:
    rules = GF180_BULK_TAP_RULES
    c = bulk_tap(doping=doping, width=1.0)
    contacts, active, metal1 = (
        region(c, "contact"),
        region(c, "comp"),
        region(c, "metal1"),
    )
    implant = region(c, "nplus" if doping == "n" else "pplus")

    assert contacts.count() >= 1
    assert all(
        p.bbox().width() == p.bbox().height() == round(rules["contact_size"] * 1000)
        for p in contacts.each()
    )
    assert enclosed(contacts, active, rules["active_enclosure_of_contact"])
    assert enclosed(contacts, metal1, rules["metal1_enclosure_of_contact"])
    assert enclosed(active, implant, rules["implant_enclosure_of_active"])
    if doping == "n":
        nwell = region(c, "nwell")
        assert enclosed(active, nwell, rules["nwell_enclosure_of_active"])
        assert min(nwell.bbox().width(), nwell.bbox().height()) >= round(
            rules["nwell_min_width"] * 1000
        )
    else:
        assert region(c, "nwell").is_empty()


@pytest.mark.skipif(
    not DRCTESTING.exists(),
    reason="needs a doplaydo/drctesting checkout (DRCTESTING_PROJECT)",
)
@pytest.mark.parametrize("doping", ["n", "p"])
def test_bulk_tap_drc_clean(doping: str, tmp_path: Path) -> None:
    gds = tmp_path / f"bulk_tap_{doping}.gds"
    bulk_tap(doping=doping, width=1.0).write_gds(gds)
    result = subprocess.run(
        [
            "uv",
            "run",
            "--project",
            str(DRCTESTING),
            "python",
            str(RUN_DRCGEN),
            "gf180",
            str(gds),
            str(tmp_path / "drc.lyrdb"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout.splitlines()[-1]) == {}
