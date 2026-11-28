# Adaptive Bandwidth Manager: M5 (controller and integration)

```bash
python3 -m unittest discover -s tests -t . -v      # 39 tests, no root
python3 main.py --mock --no-dashboard              # simulated traffic, Ctrl+C to stop
sudo ip netns exec gw ./venv/bin/python main.py    # real lab, with M2/M3/M4 in the repo
```

Requirements: Python 3, PyYAML (Flask only for M2's dashboard).

| Document | Contents |
|---|---|
| [docs/README_M5.md](docs/README_M5.md) | README section: files, options, tests, limits |
| [docs/INTEGRATION.md](docs/INTEGRATION.md) | How to plug in M2/M3/M4 and check it in the lab |
| [docs/report_ch1_introduction_architecture.md](docs/report_ch1_introduction_architecture.md) | Report: introduction and architecture |
| [docs/report_ch_m5_controller.md](docs/report_ch_m5_controller.md) | Report: algorithm, state diagram, worked example |
| [docs/example_decisions.log](docs/example_decisions.log) | Real log from a `--mock` run |
| [docs/presentation_script.md](docs/presentation_script.md) | Demo talk for M5 |
| [docs/instructor_questions.md](docs/instructor_questions.md) | 20 likely questions with answers |
