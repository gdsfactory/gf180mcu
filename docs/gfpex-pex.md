# PEX with gfpex — GF180MCU

`gf180mcu/pex/rules.py` holds the default gfpex (>= 0.4) rules for GF180MCU (gf180mcuD), a `gfschema.Technology`:
layers and GDS pairs, the KPEX computed layers, the process stack (z, thickness, dielectric k, contacts), the
parasitic tables (sheet, contact and via resistance; substrate, overlap, sidewall and side-overlap capacitance)
and the capacitance fitting factors. The tables are carried over unchanged from gf-pex `gfpexconfg/gf180mcuD.py`, which comes from
KPEX; the fitting factors are fitted against FasterCap.

## Installation

gfpex and gfschema are optional: the `pex` extra installs them from the private GDSFactory+ package index
(`gfp-private` in `pyproject.toml`). Its credentials come from the environment.

```bash
export UV_INDEX_GFP_PRIVATE_USERNAME=user UV_INDEX_GFP_PRIVATE_PASSWORD=<GF+ API key>
uv sync --extra pex
```

## Usage

```python
from gf180mcu.pex.rules import DEFAULT_PEX_RULES_CONFIG, build_pex_rules_config  # gfschema.Technology
```

## Provenance tags

Every block of numbers carries a tag:

| Tag | Meaning |
|---|---|
| `FOUNDRY <source>` | stated by a GF180MCU PDK document |
| `DERIVED <formula>` | computed from other values |
| `ASSUMED <source>` | taken from KPEX / Magic gf180mcuD tech data, no foundry page cited |
| `FASTERCAP-FIT` | fitted against FasterCap Maxwell matrices (pind-gnn `capacitance_fit`) |

The capacitance fitting factors (`ci.fitting_factors`, between the `BEGIN`/`END fitted capacitance factors`
markers) are `FASTERCAP-FIT`: gfpex's shielding-term factors, fitted against FasterCap Maxwell matrices of 3000
generated designs (median |log(gfpex / FasterCap)| coupling 0.243, substrate 0.154). They correct the
capacitance tables, whose perimeter, sidewall and side-overlap coefficients stay the KPEX/Magic values
(marked `TODO(palace)`). They were fitted on gfpex 0.3.1's box-level interfaces; gfpex 0.4 computes capacitance on
coarse polygons and has not been refit.

## Running the tests

```bash
make test-pex
```

The tests skip when gfpex is not installed. In CI, run the manual **Test PEX rules with gfpex** workflow; the repo
needs the `UV_INDEX_GFP_PRIVATE_USERNAME` and `UV_INDEX_GFP_PRIVATE_PASSWORD` secrets for the private index.
