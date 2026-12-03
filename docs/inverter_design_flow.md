# Inverter design flow: GF180MCU

This tutorial takes one inverter from schematic to signed-off layout, using only the gdsfactory tools.
It follows the classic full-custom flow: schematic, testbench, simulation, layout, DRC, LVS,
parasitic extraction and post-layout simulation.

| Step | Tool |
|---|---|
| Schematic and testbench | [oxymorph](https://github.com/gdsfactory/oxymorph) |
| Circuit simulation | ngspice and [circulax](https://github.com/gdsfactory/circulax) |
| Layout | gdsfactory, viewed with [kweb](https://github.com/gdsfactory/kweb) |
| Design rule check (DRC) | drcgen, run locally |
| Layout versus schematic (LVS) | gflvs |
| Parasitic extraction (PEX) | gfpex |

To run it: `uv sync --extra tutorial`, ngspice on the PATH, and a checkout of
[doplaydo/drctesting](https://github.com/doplaydo/drctesting) for DRC (set `DRCTESTING_PROJECT`).
The code on this page is `notebooks/inverter_design_tutorial.ipynb`, with its outputs as committed.

## 1. Process setup

Everything that depends on the process sits in this one cell.
The transistors use the minimum 3.3 V gate length; the PMOS is twice as wide as the NMOS
to balance its lower hole mobility.


```python
import json
import os
import subprocess
from pathlib import Path

import gdsfactory as gf
import gf180mcu
import matplotlib.pyplot as plt
import numpy as np
import oxymorph
import pandas as pd
from gf180mcu.cells import bulk_tap, nfet, pfet
from gf180mcu.layers import layer
from gf180mcu.schematic import MODEL_DIR
from IPython.display import IFrame, display

gf180mcu.PDK.activate()

SUPPLY_VOLTAGE = 3.3  # V
GATE_LENGTH = 0.28  # um, minimum for 3.3 V devices
NMOS_WIDTH = 0.56  # um
PMOS_WIDTH = 1.12  # um
LOAD_CAPACITANCE = 10e-15  # F, the tutorial's 0.01 pF output load
NMOS_MODEL, PMOS_MODEL = "nmos_3p3", "pmos_3p3"
SPICE_LIBRARY = f".lib '{MODEL_DIR / 'fets.lib'}' typical"
DRC_RULE_SET = "gf180"
DRCTESTING_PROJECT = Path(
    os.environ.get(
        "DRCTESTING_PROJECT", Path.home() / "Documents/GF_Software/drctesting"
    )
)

BUILD = Path("build/inverter_tutorial").resolve()
BUILD.mkdir(parents=True, exist_ok=True)
signoff = {}
```

## 2. Schematic

The inverter is one NMOS pull-down and one PMOS pull-up with shared gates and drains.
We describe it with oxymorph and wrap it as a subcircuit, the *device under test* (DUT).
oxymorph writes it out as a SPICE netlist. Sizes are in micrometres, as in the layout,
written with the SPICE `u` prefix.


```python
MOS_TERMINALS = ["drain", "gate", "source", "bulk"]  # SPICE order d g s b


def inverter_schematic(nmos_width: float = NMOS_WIDTH) -> oxymorph.Circuit:
    inverter = oxymorph.module("inverter")
    inverter.ports.extend(
        oxymorph.port(name) for name in ("in", "out", "vdd", "gnd")
    )
    inverter.add(
        oxymorph.module_reference(
            "N1", NMOS_MODEL, w=f"{nmos_width}u", l=f"GATE_LENGTHu"
        ),
        oxymorph.module_reference(
            "P1", PMOS_MODEL, w=f"PMOS_WIDTHu", l=f"GATE_LENGTHu"
        ),
    )
    inverter.connect("in", ("", "in"), ("N1", "gate"), ("P1", "gate"))
    inverter.connect("out", ("", "out"), ("N1", "drain"), ("P1", "drain"))
    inverter.connect("vdd", ("", "vdd"), ("P1", "source"), ("P1", "bulk"))
    inverter.connect("gnd", ("", "gnd"), ("N1", "source"), ("N1", "bulk"))
    circuit = oxymorph.Circuit(name="inverter", top_module="inverter").add(
        inverter
    )
    for model in (NMOS_MODEL, PMOS_MODEL):
        terminals = [oxymorph.port(name) for name in MOS_TERMINALS]
        circuit.add_ext(
            oxymorph.ext_module(
                model, ports=terminals, properties={"spice_prefix": "M"}
            )
        )
    return circuit


schematic = inverter_schematic()
print(oxymorph.write_spice(schematic))
```

    * inverter
    .subckt inverter in out vdd gnd
    MN1 out in gnd gnd nmos_3p3 w=0.56u l=0.28u
    MP1 out in vdd vdd pmos_3p3 w=1.12u l=0.28u
    .ends inverter
    .end
    


## 3. Testbench

The testbench places the DUT between a supply, an input source and a load capacitor,
just like the tutorial's `inverter_test` schematic.
Each analysis then programs the input source: a DC sweep, a square wave or a small AC signal.


```python
def inverter_testbench(dut: oxymorph.Circuit) -> oxymorph.Circuit:
    two_terminals = [oxymorph.port("p"), oxymorph.port("n")]
    bench = oxymorph.module(
        "__top__"
    )  # oxymorph writes this module's instances at the top level
    bench.add(
        oxymorph.module_reference("Xdut", dut.top_module),
        oxymorph.module_reference("VDD", "vsource", value=SUPPLY_VOLTAGE),
        oxymorph.module_reference("VIN", "vsource", value=0.0),
        oxymorph.module_reference(
            "CLOAD", "capacitor", value=LOAD_CAPACITANCE
        ),
    )
    bench.connect("in", ("Xdut", "in"), ("VIN", "p"))
    bench.connect("vdd", ("Xdut", "vdd"), ("VDD", "p"))
    bench.connect("out", ("Xdut", "out"), ("CLOAD", "p"))
    bench.connect(
        "0", ("Xdut", "gnd"), ("VDD", "n"), ("VIN", "n"), ("CLOAD", "n")
    )
    testbench = oxymorph.Circuit(
        name="inverter_testbench", top_module="__top__"
    ).add(bench)
    for module in dut.modules:
        testbench.add(module)
    for device in dut.ext_modules:
        testbench.add_ext(device)
    testbench.add_ext(
        oxymorph.ext_module(
            "vsource", ports=two_terminals, properties={"spice_prefix": ""}
        )
    )
    testbench.add_ext(
        oxymorph.ext_module(
            "capacitor", ports=two_terminals, properties={"spice_prefix": ""}
        )
    )
    return testbench


# square wave: v1 v2 delay rise fall width period
SQUARE_WAVE = f"0 SUPPLY_VOLTAGE 0 100p 100p 900p 2n"
ANALYSES = {
    "dc": [f"dc VIN 0 SUPPLY_VOLTAGE 0.005", "wrdata dc.txt v(out)"],
    "tran": [
        f"alter @VIN[pulse] = [ SQUARE_WAVE ]",
        "tran 10p 15n",
        "wrdata tran.txt v(in) v(out)",
    ],
    "ac": [
        "alter @VIN[dc] = {trip_point_v}",
        "alter @VIN[acmag] = 1",
        "ac dec 50 1k 100G",
        "wrdata ac.txt vm(out)",
    ],
}


def spice_deck(
    dut: oxymorph.Circuit, analysis: str, trip_point_v: float = 0.0
) -> str:
    netlist = oxymorph.write_spice(inverter_testbench(dut)).replace(
        ".end\n", ""
    )
    commands = "\n".join(ANALYSES[analysis]).format(trip_point_v=trip_point_v)
    return f"{netlist}SPICE_LIBRARY\n.control\n{commands}\n.endc\n.end\n"


print(spice_deck(schematic, "ac", trip_point_v=1.5))
```

    * inverter_testbench
    Xdut in out vdd 0 inverter
    VDD vdd 0 3.3
    VIN in 0 0
    CLOAD out 0 1e-14
    .subckt inverter in out vdd gnd
    MN1 out in gnd gnd nmos_3p3 w=0.56u l=0.28u
    MP1 out in vdd vdd pmos_3p3 w=1.12u l=0.28u
    .ends inverter
    .lib 'gf180mcu/models/ngspice/fets.lib' typical
    .control
    alter @VIN[dc] = 1.5
    alter @VIN[acmag] = 1
    ac dec 50 1k 100G
    wrdata ac.txt vm(out)
    .endc
    .end
    


## 4. Simulation before layout

ngspice runs the foundry BSIM4 models in batch mode; each analysis writes a small text table.
From the DC sweep we read the trip point (where `out = in`) and the output swing.
The AC sweep, biased at the trip point, gives the small-signal bandwidth.


```python
def run_ngspice(deck: str, analysis: str, label: str) -> np.ndarray:
    (BUILD / f"{label}_{analysis}.cir").write_text(deck)
    run = subprocess.run(
        ["ngspice", "-b", f"{label}_{analysis}.cir"],
        cwd=BUILD,
        capture_output=True,
        text=True,
    )
    if run.returncode != 0:
        raise RuntimeError(run.stdout[-2000:] + run.stderr[-2000:])
    return np.loadtxt(BUILD / f"{analysis}.txt")


def first_crossing(
    time: np.ndarray, signal: np.ndarray, level: float, rising: bool
) -> float:
    """When `signal` first crosses `level` (interpolated between samples)."""
    direction = 1 if rising else -1
    index = np.flatnonzero(
        (direction * (signal[:-1] - level) < 0)
        & (direction * (signal[1:] - level) >= 0)
    )[0]
    fraction = (level - signal[index]) / (signal[index + 1] - signal[index])
    return float(time[index] + fraction * (time[index + 1] - time[index]))


def measure_inverter(
    dut: oxymorph.Circuit, label: str
) -> tuple[dict[str, float], dict[str, np.ndarray]]:
    dc = run_ngspice(spice_deck(dut, "dc"), "dc", label)
    input_v, output_v = dc[:, 0], dc[:, 1]
    trip_point_v = float(
        np.interp(0.0, (output_v - input_v)[::-1], input_v[::-1])
    )
    ac = run_ngspice(spice_deck(dut, "ac", trip_point_v), "ac", label)
    frequency, gain = ac[:, 0], ac[:, 1]
    corner_gain = gain[0] / np.sqrt(2)
    if gain.min() >= corner_gain:
        raise ValueError("the AC gain never drops 3 dB")
    # interpolate the -3 dB point between sweep points (log frequency)
    log_corner = first_crossing(
        np.log10(frequency), gain, corner_gain, rising=False
    )
    tran = run_ngspice(spice_deck(dut, "tran"), "tran", label)
    time, input_wave, output_wave = tran[:, 0], tran[:, 1], tran[:, 3]
    half = SUPPLY_VOLTAGE / 2
    fall_delay = first_crossing(
        time, output_wave, half, rising=False
    ) - first_crossing(time, input_wave, half, rising=True)
    rise_delay = first_crossing(
        time, output_wave, half, rising=True
    ) - first_crossing(time, input_wave, half, rising=False)
    metrics = {
        "trip_point_v": trip_point_v,
        "swing_v": float(output_v.max() - output_v.min()),
        "bandwidth_mhz": 10**log_corner / 1e6,
        "fall_delay_ps": fall_delay
        * 1e12,  # input rising at VDD/2 to output falling at VDD/2
        "rise_delay_ps": rise_delay * 1e12,
    }
    waveforms = {"dc": dc, "ac": ac, "tran": tran}
    return metrics, waveforms


pre_layout, pre_layout_waveforms = measure_inverter(schematic, "pre_layout")
pd.Series(pre_layout, name="pre-layout")
```


    trip_point_v       1.519450
    swing_v            3.300000
    bandwidth_mhz    166.466001
    fall_delay_ps     88.496056
    rise_delay_ps     99.649058
    Name: pre-layout, dtype: float64


```python
def plot_waveforms(waveforms: dict[str, dict[str, np.ndarray]]) -> None:
    figure, (dc_axis, tran_axis, ac_axis) = plt.subplots(
        1, 3, figsize=(13, 3.6)
    )
    for label, data in waveforms.items():
        dc_axis.plot(data["dc"][:, 0], data["dc"][:, 1], label=label)
        tran_axis.plot(
            data["tran"][:, 0] * 1e9, data["tran"][:, 3], label=label
        )
        ac_axis.semilogx(
            data["ac"][:, 0], 20 * np.log10(data["ac"][:, 1]), label=label
        )
    tran_axis.plot(
        data["tran"][:, 0] * 1e9, data["tran"][:, 1], "k:", label="input"
    )
    dc_axis.set(title="DC transfer", xlabel="in (V)", ylabel="out (V)")
    tran_axis.set(
        title="Square-wave response",
        xlabel="time (ns)",
        ylabel="V",
        xlim=(0, 6),
    )
    ac_axis.set(
        title="Small-signal gain at the trip point",
        xlabel="frequency (Hz)",
        ylabel="gain (dB)",
    )
    for axis in (dc_axis, tran_axis, ac_axis):
        axis.grid(alpha=0.3)
        axis.legend()
    figure.tight_layout()


plot_waveforms({"ngspice": pre_layout_waveforms})
assert 0.3 * SUPPLY_VOLTAGE < pre_layout["trip_point_v"] < 0.7 * SUPPLY_VOLTAGE
assert pre_layout["swing_v"] > 0.9 * SUPPLY_VOLTAGE
```


    
![png](inverter_design_flow_files/inverter_design_flow_9_0.png)
    


### The same testbench in circulax

circulax is a differentiable circuit simulator written in JAX.
It cannot read the foundry BSIM4 cards, so we fit its square-law MOSFET to them:
the threshold voltage at 100 nA·W/L and the on-current at `Vgs = Vds = VDD`.
The fit captures the DC behaviour; it has no gate capacitance, so its transient is only a rough guide.


```python
import jax
import jax.numpy as jnp
from circulax import compile_circuit
from circulax.components.electronic import (
    NMOS,
    PMOS,
    Capacitor,
    PulseVoltageSource,
    VoltageSource,
)

jax.config.update("jax_enable_x64", True)


def fit_square_law(
    model: str, width_um: float, polarity: int
) -> dict[str, float]:
    supply = polarity * SUPPLY_VOLTAGE
    deck = "\n".join(
        [
            f"* {model} drain current",
            f"M1 d g 0 0 {model} w={width_um}u l=GATE_LENGTHu",
            f"VD d 0 {supply}",
            "VG g 0 0",
            SPICE_LIBRARY,
            ".control",
            f"dc VG 0 {supply} {polarity * 0.01}",
            "wrdata idvg.txt i(VD)",
            ".endc",
            ".end",
        ]
    )
    data = run_ngspice(deck, "idvg", model)
    gate_v, drain_a = np.abs(data[:, 0]), np.abs(data[:, 1])
    threshold_v = float(
        np.interp(1e-7 * width_um / GATE_LENGTH, drain_a, gate_v)
    )
    kp = (
        2
        * drain_a[-1]
        / ((width_um / GATE_LENGTH) * (SUPPLY_VOLTAGE - threshold_v) ** 2)
    )
    return {
        "Kp": kp,
        "W": width_um * 1e-6,
        "L": GATE_LENGTH * 1e-6,
        "Vth": polarity * threshold_v,
    }


nmos_fit = fit_square_law(NMOS_MODEL, NMOS_WIDTH, +1)
pmos_fit = fit_square_law(PMOS_MODEL, PMOS_WIDTH, -1)
pd.DataFrame({"NMOS": nmos_fit, "PMOS": pmos_fit})
```


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>NMOS</th>
      <th>PMOS</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>Kp</th>
      <td>3.796920e-05</td>
      <td>2.026842e-05</td>
    </tr>
    <tr>
      <th>W</th>
      <td>5.600000e-07</td>
      <td>1.120000e-06</td>
    </tr>
    <tr>
      <th>L</th>
      <td>2.800000e-07</td>
      <td>2.800000e-07</td>
    </tr>
    <tr>
      <th>Vth</th>
      <td>4.833463e-01</td>
      <td>-6.855859e-01</td>
    </tr>
  </tbody>
</table>
</div>


circulax reads a netlist as a dictionary of instances and connections.
`circulax_netlist` (in `tool_bridges.py`, in `notebooks/`) builds it from the same oxymorph testbench,
so both simulators see the same circuit.


```python
from tool_bridges import circulax_netlist

CIRCULAX_MODELS = {
    "ground": lambda: 0,
    "vsource": VoltageSource,
    "vpulse": PulseVoltageSource,
    "capacitor": Capacitor,
    NMOS_MODEL: NMOS,
    PMOS_MODEL: PMOS,
}


def simulate_with_circulax(dut: oxymorph.Circuit) -> dict[str, np.ndarray]:
    netlist = circulax_netlist(
        inverter_testbench(dut), {NMOS_MODEL: nmos_fit, PMOS_MODEL: pmos_fit}
    )
    sweep_v = jnp.linspace(0.0, SUPPLY_VOLTAGE, 331)
    dc_circuit = compile_circuit(netlist, CIRCULAX_MODELS)
    dc_out = dc_circuit.port(dc_circuit.dc(params={"VIN.V": sweep_v}), "out")
    netlist["instances"]["VIN"] = {
        "component": "vpulse",
        "settings": {
            "v1": 0.0,
            "v2": SUPPLY_VOLTAGE,
            "td": 0.0,
            "tr": 100e-12,
            "tf": 100e-12,
            "pw": 900e-12,
            "per": 2e-9,
        },
    }
    tran_circuit = compile_circuit(netlist, CIRCULAX_MODELS)
    times = jnp.linspace(0.0, 15e-9, 1501)
    solution = tran_circuit.transient(
        t0=0.0, t1=15e-9, dt0=10e-12, saveat=times, max_steps=100_000
    )
    tran_in, tran_out = (
        tran_circuit.port(solution.ys, "in"),
        tran_circuit.port(solution.ys, "out"),
    )
    return {
        "dc": np.column_stack([sweep_v, dc_out]),
        "tran": np.column_stack([times, tran_in, times, tran_out]),
    }


circulax_waveforms = simulate_with_circulax(schematic)
circulax_dc = circulax_waveforms["dc"]
circulax_trip_point_v = float(
    np.interp(
        0.0,
        (circulax_dc[:, 1] - circulax_dc[:, 0])[::-1],
        circulax_dc[::-1, 0],
    )
)
print(f"trip point, ngspice:  {pre_layout['trip_point_v']:.3f} V")
print(f"trip point, circulax: {circulax_trip_point_v:.3f} V")
```

    trip point, ngspice:  1.519 V
    trip point, circulax: 1.566 V


```python
figure, (dc_axis, tran_axis) = plt.subplots(1, 2, figsize=(10, 3.6))
for label, data in {
    "ngspice (BSIM4)": pre_layout_waveforms,
    "circulax (square law)": circulax_waveforms,
}.items():
    dc_axis.plot(data["dc"][:, 0], data["dc"][:, 1], label=label)
    tran_axis.plot(data["tran"][:, 0] * 1e9, data["tran"][:, 3], label=label)
dc_axis.set(title="DC transfer", xlabel="in (V)", ylabel="out (V)")
tran_axis.set(
    title="Square-wave response",
    xlabel="time (ns)",
    ylabel="out (V)",
    xlim=(0, 6),
)
for axis in (dc_axis, tran_axis):
    axis.grid(alpha=0.3)
    axis.legend()
figure.tight_layout()
```


    
![png](inverter_design_flow_files/inverter_design_flow_14_0.png)
    


## 5. Layout

The layout follows the tutorial's floorplan, from top to bottom:
a VDD metal-1 rail over an N+ well tap, the PMOS in its n-well, one vertical poly gate shared by both
transistors with the input contact on its left, the NMOS, and a GND rail over a P+ substrate tap.
The two drains are joined by a metal-1 strap on the right: the output.

The transistors come from the PDK with their guard rings and gate contacts turned off.
The taps come from `bulk_tap`, a PDK cell sized from the DRC values it is given.
The spacings below are the design rules that set the cell height.


```python
CONTACT_SIZE = 0.22  # CO.1
POLY_ENCLOSURE_OF_CONTACT = 0.07  # CO.3
METAL1_PAD = 0.40  # >= M1.3 minimum area 0.1444 um^2
COMP_GAP_BETWEEN_TRANSISTORS = (
    1.0  # >= 2 x 0.43: Nwell overlap of PCOMP (DF.4c) + Nwell to NCOMP (DF.16)
)
IMPLANT_BEYOND_COMP = (
    0.23  # how far the PDK transistors draw N+/P+ beyond their COMP
)
TAP_IMPLANT_HALF_HEIGHT = (
    0.34  # bulk_tap: contact/2 + COMP enclosure + implant enclosure
)
RAIL_HEIGHT = 0.5
CELL_HALF_WIDTH = 1.2
NWELL_ENCLOSURE_OF_PCOMP = 0.43  # DF.4c


def rectangle(
    component: gf.Component,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    layer_name: str,
) -> None:
    component.add_polygon(
        [(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=layer[layer_name]
    )


@gf.cell
def inverter_layout() -> gf.Component:
    c = gf.Component()
    # transistors, mirrored so their drains face right as in the tutorial
    nmos = c.add_ref(
        nfet(l_gate=GATE_LENGTH, w_gate=NMOS_WIDTH, grw=0, gate_con_pos="none")
    ).dmirror_x()
    pmos = c.add_ref(
        pfet(l_gate=GATE_LENGTH, w_gate=PMOS_WIDTH, grw=0, gate_con_pos="none")
    ).dmirror_x()
    pmos_bottom = NMOS_WIDTH / 2 + COMP_GAP_BETWEEN_TRANSISTORS
    pmos.dmovey(pmos_bottom + PMOS_WIDTH / 2)
    pmos_top = pmos_bottom + PMOS_WIDTH

    # taps under the rails, implants butting the transistors' implants
    vdd_y = pmos_top + IMPLANT_BEYOND_COMP + TAP_IMPLANT_HALF_HEIGHT
    gnd_y = -NMOS_WIDTH / 2 - IMPLANT_BEYOND_COMP - TAP_IMPLANT_HALF_HEIGHT
    c.add_ref(bulk_tap(doping="n", width=2 * CELL_HALF_WIDTH - 0.4)).dmovey(
        vdd_y
    )
    c.add_ref(bulk_tap(doping="p", width=2 * CELL_HALF_WIDTH - 0.4)).dmovey(
        gnd_y
    )
    for y in (vdd_y, gnd_y):
        rectangle(
            c,
            -CELL_HALF_WIDTH,
            y - RAIL_HEIGHT / 2,
            CELL_HALF_WIDTH,
            y + RAIL_HEIGHT / 2,
            "metal1",
        )
    nwell_top = vdd_y + 0.43
    rectangle(
        c,
        -CELL_HALF_WIDTH,
        pmos_bottom - NWELL_ENCLOSURE_OF_PCOMP,
        CELL_HALF_WIDTH,
        nwell_top,
        "nwell",
    )

    # sources to the rails (left), drains joined by the output strap (right)
    source_x, drain_x = (
        nmos.ports["Source_0"].dcenter[0],
        nmos.ports["Drain_0"].dcenter[0],
    )
    strap = nmos.ports["Source_0"].dwidth / 2
    rectangle(c, source_x - strap, gnd_y, source_x + strap, 0, "metal1")
    rectangle(
        c, source_x - strap, pmos.dcenter[1], source_x + strap, vdd_y, "metal1"
    )
    rectangle(
        c, drain_x - strap, 0, drain_x + strap, pmos.dcenter[1], "metal1"
    )

    # shared poly gate and the input contact on its left
    gate_top_of_nmos = NMOS_WIDTH / 2 + 0.22
    gate_bottom_of_pmos = pmos_bottom - 0.22
    rectangle(
        c,
        -GATE_LENGTH / 2,
        gate_top_of_nmos,
        GATE_LENGTH / 2,
        gate_bottom_of_pmos,
        "poly2",
    )
    input_y = (NMOS_WIDTH / 2 + pmos_bottom) / 2
    pad = CONTACT_SIZE / 2 + POLY_ENCLOSURE_OF_CONTACT
    input_x = -GATE_LENGTH / 2 - pad
    rectangle(c, input_x - pad, input_y - pad, 0, input_y + pad, "poly2")
    rectangle(
        c,
        input_x - CONTACT_SIZE / 2,
        input_y - CONTACT_SIZE / 2,
        input_x + CONTACT_SIZE / 2,
        input_y + CONTACT_SIZE / 2,
        "contact",
    )
    input_pin_x = (
        -CELL_HALF_WIDTH + METAL1_PAD / 2
    )  # the input pin sits on a metal-1 tab left of the contact
    rectangle(
        c,
        input_pin_x - METAL1_PAD / 2,
        input_y - METAL1_PAD / 2,
        input_x + METAL1_PAD / 2,
        input_y + METAL1_PAD / 2,
        "metal1",
    )

    # pins: label + port on metal1 for each terminal
    pins = {
        "vdd": (0, vdd_y),
        "gnd": (0, gnd_y),
        "in": (input_pin_x, input_y),
        "out": (drain_x, pmos_bottom - 0.5),
    }
    for name, (x, y) in pins.items():
        c.add_label(name, position=(x, y), layer=layer["metal1_label"])
        c.add_port(
            name,
            center=(x, y),
            width=0.2,
            orientation=90,
            layer=layer["metal1"],
            port_type="electrical",
        )
    c.flatten()
    return c


layout = inverter_layout()
gds_path = layout.write_gds(BUILD / "inverter.gds")
layout.plot()
plt.savefig(BUILD / "inverter.png", dpi=200)
print(f"cell size: {layout.dxsize:.2f} um x {layout.dysize:.2f} um")
```

    cell size: 2.50 um x 4.59 um


    
![png](inverter_design_flow_files/inverter_design_flow_16_1.png)
    


kweb serves the layout to an interactive viewer when you run the notebook (pan, zoom, toggle layers).
The static picture above is what ends up in the PDF.


```python
os.environ["KWEB_FILESLOCATION"] = str(
    BUILD
)  # kweb reads this when it is imported
from kweb.server_jupyter import start as start_kweb

start_kweb()
IFrame(
    "http://localhost:8081/view?file=inverter.gds", width="100%", height=500
)
```


## 6. Design rule check (DRC)

DRC runs locally with drcgen, gdsfactory's Python port of the GF180MCU foundry rules.
drcgen pins its own dependencies, so it runs in its own environment from a
[doplaydo/drctesting](https://github.com/doplaydo/drctesting) checkout.
`run_drcgen.py` saves a KLayout marker database and prints the violation count per rule.


```python
def run_drc(gds: Path) -> dict[str, int]:
    report = gds.with_suffix(".lyrdb")
    command = [
        "uv",
        "run",
        "--project",
        str(DRCTESTING_PROJECT),
        "python",
        "run_drcgen.py",
        DRC_RULE_SET,
        str(gds),
        str(report),
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout.splitlines()[-1])


drc_violations = run_drc(gds_path)
signoff["DRC clean"] = not drc_violations
print("DRC violations:", drc_violations or "none")
IFrame(
    "http://localhost:8081/view?file=inverter.gds&rdb=inverter.lyrdb",
    width="100%",
    height=500,
)
```

    DRC violations: none


### What a failing DRC run looks like

Here is the same inverter with two common mistakes: a metal-1 line half the 0.23 um minimum width,
and the output strap stretched to 0.1 um from the VDD rail (the minimum metal-1 spacing is 0.23 um).
DRC names the broken rule for each, and kweb marks where it is; open the marker browser to step through them.


```python
@gf.cell
def inverter_with_drc_errors() -> gf.Component:
    c = gf.Component()
    c.add_ref(inverter_layout())
    drain_x = layout.ports["out"].dcenter[0]
    vdd_y = layout.ports["vdd"].dcenter[1]
    gnd_y = layout.ports["gnd"].dcenter[1]
    # metal-1 line 0.115 um wide, below the GND rail (rule M1.1)
    rectangle(
        c,
        -CELL_HALF_WIDTH,
        gnd_y - 1,
        CELL_HALF_WIDTH,
        gnd_y - 0.885,
        "metal1",
    )
    # output strap ending 0.1 um below the VDD rail (rule M1.2a)
    vdd_rail_bottom = vdd_y - RAIL_HEIGHT / 2
    rectangle(
        c, drain_x - 0.15, 1.0, drain_x + 0.15, vdd_rail_bottom - 0.1, "metal1"
    )
    return c


broken_drc_layout = inverter_with_drc_errors()
broken_drc_violations = run_drc(
    broken_drc_layout.write_gds(BUILD / "inverter_drc_errors.gds")
)
# if these are not caught, the clean result above means nothing
assert {"M1.1", "M1.2a"} <= broken_drc_violations.keys(), broken_drc_violations
display(
    pd.Series(broken_drc_violations, name="violations").rename_axis("rule")
)
IFrame(
    "http://localhost:8081/view?file=inverter_drc_errors.gds"
    "&rdb=inverter_drc_errors.lyrdb",
    width="100%",
    height=500,
)
```


    rule
    M1.1     1
    M1.2a    1
    Name: violations, dtype: int64


![inverter_drc_errors: DRC markers in red](inverter_design_flow_files/inverter_drc_errors.png)


## 7. Layout versus schematic (LVS)

gflvs extracts the transistors and nets from the layout and compares them with the oxymorph schematic.
The rules are the PDK's defaults, `gf180mcu.lvs.rules.DEFAULT_LVS_CONFIG`:
a device template says which layer shapes form a transistor and its drain, source, gate and bulk
(the transistors use gflvs's `mosfet` base template, which measures W, L and the finger count on the terminals);
the connectivity says which layers touch electrically.
An NMOS sits outside the n-well (N+ drain and source, P+ bulk tap), a PMOS inside it (P+ drain and source, N+ tap);
a "reach" region around the gate ties the tap, which sits under the rail, to its transistor.
Drain and source are interchangeable, so the mirrored transistors still match.


```python
import gflvs
from gf180mcu.lvs.rules import DEFAULT_LVS_CONFIG

lvs_clean, extracted_netlist, layout_to_netlist, lvs_report = gflvs.lvs(
    schematic, layout, DEFAULT_LVS_CONFIG
)
signoff["LVS clean"] = lvs_clean
print("LVS:", "the netlists match" if lvs_clean else "MISMATCH")
print(
    pd.Series([item.category for item in lvs_report.items], dtype=str)
    .value_counts()
    .to_string()
)
```

    LVS: the netlists match
    ERC/open    5


```python
devices = [
    reference
    for device in layout_to_netlist.devices
    for reference in device.device_references
]
lvs_summary = pd.DataFrame(
    {
        "layout": [
            len(layout_to_netlist.nets),
            sum(d.class_name == PMOS_MODEL for d in devices),
            sum(d.class_name == NMOS_MODEL for d in devices),
        ],
        "schematic": [4, 1, 1],
    },
    index=["nets", "pmos", "nmos"],
)  # the same summary as the tutorial's "Net-list summary"
assert all(
    any(t.name == "Bulk" for t in device.terminals) for device in devices
), "a transistor has no bulk tap"
lvs_summary
```


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>layout</th>
      <th>schematic</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>nets</th>
      <td>4</td>
      <td>4</td>
    </tr>
    <tr>
      <th>pmos</th>
      <td>1</td>
      <td>1</td>
    </tr>
    <tr>
      <th>nmos</th>
      <td>1</td>
      <td>1</td>
    </tr>
  </tbody>
</table>
</div>


### What a failing LVS run looks like

Two classic mistakes: a metal-1 bridge that shorts the output to VDD,
and a schematic whose NMOS is twice as wide as the one drawn.
gflvs names each problem; the table lists only errors, because the `ERC/open` warnings also show up on the clean run above.


```python
from gflvs.gflvs_schema import LvsErrorSeverity


def lvs_errors(report) -> pd.DataFrame:
    errors = [
        item
        for item in report.items
        if item.severity == LvsErrorSeverity.LVS_ERROR_SEVERITY_ERROR
    ]
    return pd.DataFrame(
        {
            "category": [error.category for error in errors],
            "message": [error.comment for error in errors],
        }
    )


@gf.cell
def inverter_with_short() -> gf.Component:
    c = gf.Component()
    c.add_ref(inverter_layout())
    drain_x = layout.ports["out"].dcenter[0]
    vdd_y = layout.ports["vdd"].dcenter[1]
    # the output strap runs on into the VDD rail
    rectangle(c, drain_x - 0.15, 1.0, drain_x + 0.15, vdd_y, "metal1")
    c.add_ports(layout.ports)
    c.flatten()
    return c


shorted_layout = inverter_with_short()
shorted_clean, *_, shorted_report = gflvs.lvs(
    schematic, shorted_layout, DEFAULT_LVS_CONFIG
)
print("output shorted to VDD:")
print(lvs_errors(shorted_report).to_string(index=False))

wrong_size_clean, *_, wrong_size_report = gflvs.lvs(
    inverter_schematic(nmos_width=2 * NMOS_WIDTH), layout, DEFAULT_LVS_CONFIG
)
print("schematic NMOS twice as wide as the layout:")
print(lvs_errors(wrong_size_report).to_string(index=False))
assert not shorted_clean and not wrong_size_clean
```

    output shorted to VDD:
                  category                                         message
    LVS/net_count_mismatch net:electrical: 4 in the reference, 3 in layout
    schematic NMOS twice as wide as the layout:
                  category                                                                                message
    LVS/parameter_mismatch inverter_layout/inverter_layout/nmos_3p3_0: w is 1.12 in the reference, 0.56 in layout


## 8. Parasitic extraction (PEX)

gfpex computes the resistance of every wire and contact and the capacitance of every net, to the substrate and
between nets, from the PDK's process stack (`DEFAULT_PEX_RULES_CONFIG`).
It reads the record gflvs wrote as is: LVS's cross-reference names everything after the schematic,
and the pins come from the layout's ports.


```python
import gfpex
from gf180mcu.pex.rules import DEFAULT_PEX_RULES_CONFIG
```

Extraction, then back-annotation: every transistor terminal becomes a node of the extracted RC network,
and the result is a SPICE subcircuit with the same pins as the schematic.


```python
extracted_inverter, pex_report = gfpex.ParasiticExtractor().extract(
    schematic,
    layout_to_netlist,
    DEFAULT_PEX_RULES_CONFIG,
    gfpex.PexConfig(mode=gfpex.PexExtractionMode.R_C_CC),
)
post_layout_spice = oxymorph.write_spice(extracted_inverter)
(BUILD / "inverter_post_layout.spice").write_text(post_layout_spice)
elements = {
    line.split()[0][0].upper()
    for line in post_layout_spice.splitlines()
    if line and line[0].isalpha()
}
signoff["PEX done"] = {"R", "C"} <= elements
print("\n".join(post_layout_spice.splitlines()[:12]), "\n...")
display(pex_report.resistance_table.round(2))
display(
    pex_report.capacitance_table.groupby("net")["capacitance_ff"]
    .sum()
    .round(3)
    .to_frame("total capacitance (fF)")
)
```

    * inverter
    .subckt inverter in out vdd gnd
    MN1 N1/drain N1/gate N1/source N1/bulk nmos_3p3 w=0.56u l=0.28u
    MP1 P1/drain N1/gate P1/source P1/bulk pmos_3p3 w=1.12u l=0.28u
    Rgnd_0 gnd N1/bulk 0.308372
    Rgnd_1 gnd N1/source 3.94653
    Rgnd_2 N1/bulk N1/source 46.2316
    Rin_0 in N1/gate 1.36649
    Rout_0 out N1/drain 3.57249
    Rout_1 out P1/drain 1.03677
    Rout_2 N1/drain P1/drain 25810
    Rvdd_0 vdd P1/bulk 0.350499 
    ...


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>net</th>
      <th>source</th>
      <th>sink</th>
      <th>resistance_ohm</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>0</th>
      <td>gnd</td>
      <td>gnd</td>
      <td>N1/bulk</td>
      <td>0.31</td>
    </tr>
    <tr>
      <th>1</th>
      <td>gnd</td>
      <td>gnd</td>
      <td>N1/source</td>
      <td>3.64</td>
    </tr>
    <tr>
      <th>2</th>
      <td>gnd</td>
      <td>N1/bulk</td>
      <td>N1/source</td>
      <td>3.90</td>
    </tr>
    <tr>
      <th>3</th>
      <td>in</td>
      <td>in</td>
      <td>N1/gate</td>
      <td>1.37</td>
    </tr>
    <tr>
      <th>4</th>
      <td>out</td>
      <td>out</td>
      <td>N1/drain</td>
      <td>3.57</td>
    </tr>
    <tr>
      <th>5</th>
      <td>out</td>
      <td>out</td>
      <td>P1/drain</td>
      <td>1.04</td>
    </tr>
    <tr>
      <th>6</th>
      <td>out</td>
      <td>N1/drain</td>
      <td>P1/drain</td>
      <td>4.61</td>
    </tr>
    <tr>
      <th>7</th>
      <td>vdd</td>
      <td>vdd</td>
      <td>P1/bulk</td>
      <td>0.35</td>
    </tr>
    <tr>
      <th>8</th>
      <td>vdd</td>
      <td>vdd</td>
      <td>P1/source</td>
      <td>0.98</td>
    </tr>
    <tr>
      <th>9</th>
      <td>vdd</td>
      <td>P1/bulk</td>
      <td>P1/source</td>
      <td>1.31</td>
    </tr>
  </tbody>
</table>
</div>


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>total capacitance (fF)</th>
    </tr>
    <tr>
      <th>net</th>
      <th></th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>gnd</th>
      <td>0.215</td>
    </tr>
    <tr>
      <th>in</th>
      <td>0.058</td>
    </tr>
    <tr>
      <th>out</th>
      <td>0.138</td>
    </tr>
    <tr>
      <th>vdd</th>
      <td>0.223</td>
    </tr>
  </tbody>
</table>
</div>


## 9. Simulation after layout

The extracted inverter drops into the same testbench as the schematic one.
We compare trip point, output swing and bandwidth; each must stay within 10% of the pre-layout value.


```python
post_layout, post_layout_waveforms = measure_inverter(
    extracted_inverter, "post_layout"
)
comparison = pd.DataFrame(
    {"pre-layout": pre_layout, "post-layout": post_layout}
)
comparison["change (%)"] = 100 * (
    comparison["post-layout"] / comparison["pre-layout"] - 1
)
gated = ["trip_point_v", "swing_v", "bandwidth_mhz"]
signoff["post-layout within 10%"] = bool(
    (comparison.loc[gated, "change (%)"].abs() <= 10).all()
)
plot_waveforms(
    {"pre-layout": pre_layout_waveforms, "post-layout": post_layout_waveforms}
)
comparison.round(3)
```


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>pre-layout</th>
      <th>post-layout</th>
      <th>change (%)</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>trip_point_v</th>
      <td>1.519</td>
      <td>1.520</td>
      <td>0.008</td>
    </tr>
    <tr>
      <th>swing_v</th>
      <td>3.300</td>
      <td>3.300</td>
      <td>-0.000</td>
    </tr>
    <tr>
      <th>bandwidth_mhz</th>
      <td>166.466</td>
      <td>164.155</td>
      <td>-1.388</td>
    </tr>
    <tr>
      <th>fall_delay_ps</th>
      <td>88.496</td>
      <td>89.527</td>
      <td>1.165</td>
    </tr>
    <tr>
      <th>rise_delay_ps</th>
      <td>99.649</td>
      <td>100.745</td>
      <td>1.100</td>
    </tr>
  </tbody>
</table>
</div>


    
![png](inverter_design_flow_files/inverter_design_flow_33_1.png)
    


## 10. Sign-off summary


```python
summary = pd.Series(signoff, name="result").map({True: "PASS", False: "FAIL"})
display(summary.to_frame())
assert all(signoff.values()), signoff
```


<div>
<style scoped>
    .dataframe tbody tr th:only-of-type {
        vertical-align: middle;
    }

    .dataframe tbody tr th {
        vertical-align: top;
    }

    .dataframe thead th {
        text-align: right;
    }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr style="text-align: right;">
      <th></th>
      <th>result</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <th>DRC clean</th>
      <td>PASS</td>
    </tr>
    <tr>
      <th>LVS clean</th>
      <td>PASS</td>
    </tr>
    <tr>
      <th>PEX done</th>
      <td>PASS</td>
    </tr>
    <tr>
      <th>post-layout within 10%</th>
      <td>PASS</td>
    </tr>
  </tbody>
</table>
</div>

