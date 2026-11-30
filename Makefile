install:
	git submodule update --init --recursive
	uv venv --python 3.12
	uv sync --extra docs

all:
	uv run python gf180mcu/samples/all_cells.py

dev:
	uv venv --python 3.12
	uv sync --all-extras
	curl -sf https://raw.githubusercontent.com/doplaydo/pdk-ci-workflow-public/main/templates/.pre-commit-config.yaml -o .pre-commit-config.yaml
	uv run pre-commit clean
	uv run pre-commit install

tech:
	python install_tech.py

test:
	uv run pytest -s

test-pex:
	uv run --no-sync python -c "import gfpex.gfpex"  # fail here, not skip in pytest, if gfpex or a dependency is missing
	uv run --no-sync pytest tests/test_pex_gf180mcu.py -v

test-ports:
	uv run pytest -s tests/test_components.py::test_optical_port_positions

test-force: install
	uv run pytest -s --update-gds-refs --force-regen

cov:
	uv run pytest --cov=gf180

update:
	pur

update-pre:
	pre-commit autoupdate --bleeding-edge

git-rm-merged:
	git branch -D `git branch --merged | grep -v \* | xargs`

release:
	git push
	git push origin --tags

build: submodules
	rm -rf dist
	pip install build
	python -m build

jupytext:
	jupytext docs/**/*.ipynb --to py

notebooks:
	jupytext docs/**/*.py --to ipynb

nbdocs:
	rm -rf docs/intro.md
	find notebooks -maxdepth 1 -mindepth 1 -name "*.ipynb" ! -name "inverter_design_tutorial.ipynb" | sort | \
		xargs -P4 -I{} uv run --extra docs jupyter nbconvert \
			--execute --to markdown --embed-images {} --output-dir docs
	# committed outputs: running it needs ngspice, a drctesting checkout and gfpex (see the notebook)
	uv run --extra docs jupyter nbconvert --to markdown --embed-images notebooks/inverter_design_tutorial.ipynb --output-dir docs
	uv run python docs/hooks.py docs/intro.md

sync-docs:
	uv run python -c "import re; from pathlib import Path; t=Path('CHANGELOG.md').read_text(); Path('docs/changelog.md').write_text(re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', t))"
	cp README.md docs/index.md

submodules:
	git submodule update --init --recursive gf180mcu/src/gf180mcu_fd_io gf180mcu/src/gf180mcu_fd_sc_mcu7t5v0 gf180mcu/src/gf180mcu_fd_sc_mcu9t5v0

docs-pdf: submodules nbdocs sync-docs
	uv run python .github/write_layer_stack.py
	uv run mkdocs build -f mkdocs-pdf.yml

docs: submodules nbdocs sync-docs
	uv run python docs/write_cells.py
	uv run python .github/write_layer_stack.py
	uv run --extra docs zensical build -f docs/zensical.toml

docs-serve: submodules nbdocs sync-docs
	uv run python docs/write_cells.py
	uv run python .github/write_layer_stack.py
	uv run --extra docs zensical serve -f docs/zensical.toml -a localhost:8080

update-changelog:
	claude -p "remove links and make a user friendly changelog from @CHANGELOG.md to @docs/changelog.md"

.PHONY: drc drc-sample doc docs test-pex docs-pdf docs-serve submodules build update-changelog
