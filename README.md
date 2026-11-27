# Experiment control and SAXS data reduction

This repository provides Python software for automated chemistry experiments and a SAXS data-reduction workflow with publication data. The hardware-control software and the SAXS workflow are described separately below.

---

## Table of Contents
1. [Hardware control / Synthesis automation setup](#hardware-control--synthesis-automation-setup)\
1.1 [Software architecture](#software-architecture)\
1.2 [Running the simulated example](#running-the-simulated-example)\
1.3 [Defining a topology and inspecting a transfer](#defining-a-topology-and-inspecting-a-transfer)\
1.4 [Command execution units and stored state](#command-execution-units-and-stored-state)\
1.5 [Recipes, queues and the graphical interface](#recipes-queues-and-the-graphical-interface)\
1.6 [Measurement logging and digital signals](#measurement-logging-and-digital-signals)\
1.7 [Connecting physical devices and extending the software](#connecting-physical-devices-and-extending-the-software)
2. [SAXS In-Situ Flow-Through Data Reduction & Publication Repository](#saxs-in-situ-flow-through-data-reduction--publication-repository)\
2.1 [Experimental & Beamline Parameters](#experimental--beamline-parameters)\
2.2 [Experiment Scans & Flow-Through Beamtime](#experiment-scans--flow-through-beamtime)\
2.3 [Mathematical Data Reduction & Error Propagation](#mathematical-data-reduction--error-propagation)\
2.4 [Reproducibility & Execution Guide](#reproducibility--execution-guide)\
2.5 [Interactive Publication Report](#interactive-publication-report)\
2.6 [Data Governance & Provenance](#data-governance--provenance)
3. [Directory Structure & Data Dictionary](#directory-structure--data-dictionary)

---


# Hardware control & Synthesis automation setup

![Example flow-through experiment setup](/pictures/Flow-Through-setup_horizontal_boxes.png)

The control software coordinates liquid transfers, reactor heating and stirring, circulation, and measurement logging. The illustration shows one possible arrangement of a reactor, pumps, a valve, and a measurement capillary. Each experiment defines its own devices and connections; the command layer then resolves operations against that configuration.

## Software architecture

The software separates device communication from the description and execution of an experiment:

1. **Device drivers** open serial connections and expose operations such as selecting a valve port, running a pump, or setting a temperature.
2. **Topology definitions** describe named devices, liquid endpoints, connections, valve ports, and configuration values in a Python dictionary. `build_topology()` converts this dictionary into a `SetupTopology` graph without initializing hardware.
3. **Command functions** resolve routes, validate supported inputs and inventories, and optionally invoke the registered device drivers. They also maintain the software's record of device state and liquid volumes.
4. **Recipes** specify ordered command names and keyword arguments. Recipe runners dispatch those commands as Python function calls and provide progress, pause, resume, and stop controls.
5. **The GUI and logger** present stored state and record hotplate measurements and optional digital-trigger transitions.

| Module | Responsibility and principal interfaces |
| :--- | :--- |
| [`simulated_exp.py`](/experiment_control/simulated_exp.py) | Example setup dictionaries, simulated devices, recipes, and GUI launch configuration. Use it as a structural reference when assembling an experiment. |
| [`exp_topology.py`](/experiment_control/exp_topology.py) | `Node`, `Connection`, `Route`, and `SetupTopology`; dictionary-based construction, route finding, runtime state, and GUI snapshots. |
| [`basic_commands.py`](/experiment_control/basic_commands.py) | Liquid transfers, reactor operations, manual device control, circulation, logging integration, and cooperative cancellation. |
| [`exp_recipe.py`](/experiment_control/exp_recipe.py) | `build_recipe()`, `ExperimentRunner`, and `ExperimentQueueRunner`; maps action names to Python callables and executes steps sequentially. |
| [`chemistry_gui.py`](/experiment_control/chemistry_gui.py) | PySide6 interface for topology visualization, manual operations, logging, and recipe control. `GuiContext` supplies the topology and named runners. |
| [`data_logger.py`](/experiment_control/data_logger.py) | `DataLogger`; background hotplate acquisition, cached measurements, measurement files, and optional CTS-transition logs. |
| [`Longer.py`](/experiment_control/Longer.py) | `PUMP` and `simPUMP`; Longer peristaltic-pump commands and variable-speed circulation workers. `OpenPort()` opens a serial connection. |
| [`magnetic_stirrer.py`](/experiment_control/magnetic_stirrer.py) | `IkaLabDevice` and `simIkaLabDevice`; IKA heating/stirring commands and measurement properties. |
| [`synthesis_devices.py`](/experiment_control/synthesis_devices.py) | `ViciActuator`, `AladdinPump`, and their simulated counterparts; valve selection and syringe withdrawal/infusion. |
| [`validation.py`](/experiment_control/validation.py) | Shared finite-number validation used by commands, drivers, logging, and recipe timing. |

Classes and functions contain docstrings describing their arguments, units, return values, and relevant execution behavior.

## Running the simulated example

The control modules use Python 3.10-or-later syntax. Their external dependencies are `pyserial`, `tqdm`, and `PySide6`; these are separate from the dependencies of the SAXS workflow. From the repository root, install them in your Python environment and launch the example:

```bash
python -m pip install pyserial tqdm PySide6
python -m experiment_control.simulated_exp
```

The example opens the GUI using simulated device handles. The current configuration selects `setup_2` and exposes `RECIPE_1_RUNNER`; starting the experiment is a separate GUI action. Review the setup and recipe definitions when adapting this file, since recipe node names must match the selected topology.

Simulation exercises the software interfaces without communicating with physical devices. It does not model chemistry, thermal equilibration, or fluid dynamics. Some simulated operations retain delays: the valve uses fixed settling waits, the syringe can simulate transfer time, and the simulated peristaltic driver's finite-duration `Set_speed()` currently waits five seconds regardless of the requested duration. Simulated hotplate targets are reached immediately.

Importing `simulated_exp.py` constructs its example devices and logger, which creates output files. For an independent experiment, define the topology and handles in a separate script rather than importing that module solely to obtain a topology.

## Defining a topology and inspecting a transfer

A topology dictionary uses four main entries:

- `devices`: named components with a `kind`, an optional driver object under `handle`, and configuration or initial-state values.
- `endpoints`: sources and receiving containers, optionally specifying `contents`, `volume_ml`, and `max_volume_ml`.
- `valve_ports`: mappings from each valve's named connections to selectable port numbers. A port specification may also explicitly name its target using `connects_to`.
- `connections`: links between named nodes, optionally carrying valve-role or pump-direction metadata. These include tubing and associations such as a reactor's attached hotplate.

The following example constructs a graph and inspects a transfer without opening serial ports or changing stored inventories. The calibration values are illustrative and must be replaced by measurements for a physical setup.

```python
from experiment_control.exp_topology import build_topology
from experiment_control.basic_commands import move_liquid

setup = build_topology({
    "devices": {
        "valve1": {"kind": "valve"},
        "pump1": {
            "kind": "peristaltic_pump",
            "CW_flow": (100, 10.0),   # Reference rpm and flow in mL/min.
            "CCW_flow": (100, 9.0),
        },
        "reactor": {
            "kind": "reactor", "volume_ml": 0.0, "max_volume_ml": 100.0,
        },
    },
    "endpoints": {
        "water": {"kind": "source", "volume_ml": 1000.0},
        "waste": {"kind": "container", "volume_ml": 0.0, "max_volume_ml": 1000.0},
    },
    "valve_ports": {"valve1": {"water": 1, "waste": 2}},
    "connections": [
        ("valve1", "pump1", {"valve_port_role": "common"}),
        ("pump1", "reactor", {"pump_direction": "CW"}),
    ],
})

plan = move_liquid(
    "water", "reactor", 5.0,
    topology=setup,
    execute=False,
    update_volumes=False,
)
print(plan.as_path())  # water -> valve1 -> pump1 -> reactor
print(plan.as_dict())  # Route, ordered device actions, and volume changes.
```

`pump_direction` describes movement from the first node of a connection to the second; reverse traversal reverses the direction. `CW_flow` and `CCW_flow` store direction-specific `(rpm, mL/min)` reference pairs. The command layer uses these pairs to infer a missing speed or flow by linear scaling. Where both inputs and calibration are absent, the current implementation falls back to 999 rpm and 120 mL/min; these defaults are not measured calibration.

Valve connections distinguish selectable **leaf** ports from the **common** port. A route cannot cross directly from one leaf to another. Syringe transfers can revisit the common-side valve connection to withdraw from one port and infuse through another. Liquid-transfer planning supports one distinct pump per route; an arbitrary connected graph is not necessarily an executable transfer path.

## Command execution, units, and stored state

Volumes are in **mL**, flow rates in **mL/min**, temperatures in **degrees Celsius**, and rotation rates in **rpm**. Most duration arguments use seconds; circulation's `duration_hours` and the low-level variable-speed pump `timer` use hours. Syringe direction `WDR` means withdrawal into the syringe, and `INF` means infusion out of it.

| Operation | Execution and state behavior |
| :--- | :--- |
| `move_liquid()`, `fill_reactor()`, `empty_reactor()` | Default to `execute=False`, but update stored inventories because `update_volumes=True` by default. Use both `execute=False` and `update_volumes=False` for inspection without inventory changes. |
| `cleaning()` | Performs drain, rinse, wait, and drain cycles. Waiting also occurs with `execute=False`. With execution enabled, stirring defaults to 500 rpm; pass `stir_rpm=None` to disable it. The GUI's cleaning "off" setting supplies this value explicitly. |
| Manual valve and pump commands | Generally default to `execute=True`. Their `execute=False` mode still updates modeled device state; manual pump commands do not reconcile source and destination inventories. |
| Heating and stirring commands | Act immediately on a named device or supplied handle. Optional target waits block the calling thread. Reactor helpers locate the attached hotplate through the topology. |
| Circulation commands | Start or control a dedicated peristaltic pump's background speed cycle. They do not use the liquid-transfer planner or change endpoint inventories. |

Pass the experiment's own `topology` to commands. Omitting it creates an example topology without hardware handles; it does not select the setup currently displayed in another GUI or script.

Node `metadata` holds configuration and inventory information, while `state` holds runtime values. Command helpers commonly synchronize both. Stored volumes reflect requested transfers and driver-reported or modeled syringe contents; they are not independent volume measurements. An interrupted timed peristaltic transfer can update inventories using an elapsed-time estimate marked `volume_status="estimated"`.

A `CommandError` reports command validation failures, `TopologyError` reports graph/route errors, and `CommandAborted` signals cooperative cancellation. Raising an exception prevents subsequent statements in that call from executing; it does not, by itself, stop a device already running.

## Recipes, queues, and the graphical interface

Each recipe step contains an `action`, optional display `label`, and the keyword arguments accepted by that action. `build_recipe()` validates the structure; the runner resolves action names and invokes their Python functions. Execution flags retain each command's defaults, so there is no global recipe dry-run mode.

Continuing with the topology above, this example updates modeled inventory without operating devices:

```python
from experiment_control.exp_recipe import build_recipe, ExperimentRunner

recipe = build_recipe({
    "name": "modeled_transfer",
    "steps": [
        {"action": "fill_reactor", "source": "water", "ml": 5.0,
         "execute": False, "update_volumes": True},
        {"action": "wait", "duration_s": 0.1},
    ],
})
runner = ExperimentRunner(recipe, topology=setup)
runner.start()
runner.wait_until_finished()
print(runner.snapshot())
```

For physical liquid transfers, attach device handles and explicitly set `execute=True` in the relevant recipe steps. `ExperimentQueueRunner` executes several recipes sequentially on the same topology and can create a separate hotplate log for each recipe. Create a new runner to repeat a completed, stopped, or failed run.

Pauses take effect during recipe waits and between command steps. A blocking hardware operation requires its own interruption support. `runner.stop()` requests cooperative cancellation; it does not send stop commands to every device. `emergency_stop()` attempts to stop registered pumps, heating/stirring, runners, and optionally loggers, and returns a software report of the operations completed. That report is not independent confirmation of physical device state.

The GUI displays topology, device state, liquid operations, logging, and recipe controls. Command work is dispatched to background threads, with completion callbacks processed on the GUI thread. The periodic refresh mainly displays stored state; serial-cable signals are polled separately. Endpoint **Refill** and **Empty** maintenance controls record manually changed inventories without actuating pumps. The three-button stop sequence invokes the software emergency-stop helper.

## Measurement logging and digital signals

`DataLogger` records external probe temperature, internal hotplate temperature, target temperature, measured and target stirring rates, viscosity trend, and heating/stirring flags. Its logging interval (`timer`, or `log_interval_s` in command helpers) and hardware-read interval (`hardware_refresh_s`) are independent and expressed in seconds.

Logger construction creates its directory and file header; `start()` begins background acquisition. The default output directory is `experiment_control/measurement_data/`, and `save_folder` selects another location. Measurements are written to comma-separated `.txt` files with timestamps; optional CTS transitions are written to a separate `.log` file. `add_comment()` appends timestamped annotations. `pause()`, `resume()`, and `stop()` control acquisition; a normal stop of an active logger attempts a final refreshed measurement.

A logging interval shorter than the hardware-read interval produces repeated cached values. Exceptions, nonfinite measurements, and the device's read-error sentinel (default `-999`) reject the entire new sample and preserve the last valid cache. Until a first successful read, the cache contains its initialized values. File rows do not currently include a per-row freshness flag, so a new row should not automatically be interpreted as a new successful hardware acquisition. Enable `verbose=True` for diagnostic read-failure messages.

A serial cable can provide a CTS input for transition logging and an RTS output controlled through `set_serial_rts()`. This is digital-signal integration, not a general beamline metadata acquisition interface. The demonstration's `DummyCable` stores Boolean values without simulating electrical coupling or external acquisition timing.

## Connecting physical devices and extending the software

The included drivers target IKA hotplates/stirrers, Longer peristaltic pumps, WPI Aladdin syringe pumps, and VICI multi-position valves. The VICI driver configures ten selectable positions. Compatibility with another model depends on its serial settings and command protocol.

To assemble a physical experiment:

1. Instantiate the appropriate drivers with the actual serial ports and device parameters. `OpenPort()` returns `(connection, True)` for the Longer driver or raises an error; pass that connection to `PUMP`. Other physical driver constructors open their ports directly.
2. Attach each object under the corresponding topology node's `handle` key. Specify actual tubing connections, valve ports, initial volumes, capacities, and measured pump calibration.
3. Inspect routes and plans with hardware execution and inventory updates disabled, as in the topology example above.
4. Supply the same topology to command functions, recipe runners, loggers, and `GuiContext`. Enable physical execution explicitly for liquid-transfer steps.
5. Stop the active operations and close/disconnect the device handles at the end of the experiment. Closing a serial connection alone does not universally send a device stop command.

For another hardware family, implement an adapter exposing the methods and measurement attributes required by the relevant command helpers. Extend the command layer and recipe action registry when the adapter introduces new operations. This preserves the separation between device communication, topology, and experimental procedures.

---

# SAXS In-Situ Flow-Through Data Reduction & Publication Repository

[![Beamline](https://img.shields.io/badge/Beamline-BESSY%20II%20%C2%B5Spot-blue)](https://www.helmholtz-berlin.de/)
[![Energy](https://img.shields.io/badge/Beam%20Energy-18.00%20keV-orange)]()
[![Detector](https://img.shields.io/badge/Detector-Dectris%20Eiger%209M-green)]()
[![Uncertainty](https://img.shields.io/badge/Uncertainty-7--Component%20Analytical-purple)]()
[![Self--Contained](https://img.shields.io/badge/Data%20Integrity-100%25%20Physical%20(No%20Symlinks)-teal)]()

Publication dataset and reduction pipeline for Small-Angle X-ray Scattering (SAXS) measurements collected at the **BESSY II µSpot (myspot)** beamline (Helmholtz-Zentrum Berlin, March 2026 beamtime).

This repository contains raw detector frames, beamline metadata, geometry calibration files, reduced 1D and 2D profiles, figures, and an HTML report. All files are stored as physical copies without symlinks.

---

## Experimental & Beamline Parameters

| Parameter | Value | Details / Notes |
| :--- | :--- | :--- |
| **Synchrotron Light Source** | **BESSY II** (Berlin, Germany) | Helmholtz-Zentrum Berlin für Materialien und Energie |
| **Beamline** | **µSpot (myspot)** | Microfocus SAXS/WAXS/XRF endstation |
| **X-ray Photon Energy** | **18.00 keV** | Monochromatic beam ($\mathrm{Si}(111)$ double crystal monochromator) |
| **X-ray Wavelength ($\lambda$)** | **$0.0688916\ \mathrm{nm}$** ($0.6889\ \mathrm{Å}$) | Calibrated via [`calib.poni`](/SAXS_data_reduction/calibration/calib.poni) |
| **Detector System** | **Dectris Eiger 9M** | Hybrid photon counting (HPC) active pixel detector |
| **Detector Dimensions** | $3110 \times 3269$ pixels | Active area $\approx 233.25 \times 245.18\ \mathrm{mm}^2$ |
| **Pixel Pitch** | $75.0 \times 75.0\ \mu\mathrm{m}^2$ | Isotropic square pixels |
| **Sample-to-Detector Distance** | **$0.37328\ \mathrm{m}$ ($37.33\ \mathrm{cm}$)** | [`calib.poni`](/SAXS_data_reduction/calibration/calib.poni) parameter `Distance: 0.373278` |
| **Direct Beam Center $(X_0, Y_0)$** | **$(1638.14, 1412.06)\ \mathrm{px}$** | `poni1 = 0.105904 m`, `poni2 = 0.122860 m` |
| **Detector Tilt Angles** | $\mathrm{Rot}_1 = 0.00113\ \mathrm{rad}$, $\mathrm{Rot}_2 = -0.00643\ \mathrm{rad}$ | Planar orthogonal alignment |
| **Absolute Standard Standardizer** | **Glassy Carbon Standard** | $K_{std} = 385.2002 \pm 1.3760\ \mathrm{cm}^{-1}/(\mathrm{cts}/\mathrm{mon})$ |
| **Calibration Reference Standard**| **Quartz Capillary** | Reference run scans 57–58 (`quartz57_58.tiff`) |

---

## Experiment Scans & Flow-Through Beamtime

The in-situ flow-through reaction was monitored continuously over **16.15 hours**, comprising **3,134 distinct acquisition frames** across consecutive SPEC scans:

| Series Identifier | SPEC Scan Range | Primary Focus & Description |
| :--- | :--- | :--- |
| **Exp2_1** | **Scan #184 to #274** | **In-situ kinetic flow-through series (Part 1, 0.0 h to 11.2 h)** |
| **Exp2_2** | **Scan #275 to #292** | **In-situ kinetic flow-through series (Part 2, 11.2 h to 16.15 h)** |
| **Exp2_1 Scan #184 (Frame 1)** | Scan #184, frame 1 | **Primary publication frame** ($t = 0.0\ \mathrm{h}$) |
| **CapillaryTop Scan #63** | Scan #63 (all 11 frames) | **Buffer baseline scan** ($15\ \mathrm{s}$, $I_0 = 973,266$) |

---

## Mathematical Data Reduction & Error Propagation

Data reduction transforms raw 2D pixel count arrays into absolute macroscopic differential scattering cross-sections $\frac{d\Sigma}{d\Omega}(q)\ [\mathrm{cm}^{-1}]$ with analytical variance propagation matching Spiger `integrator20.py`:

### 1. Detector Masking (Gaps, Borders, Dead and Hot Pixels)
To prevent pane border lines and detector defect artifacts, an expanded mask $M(x, y)$ ($787,976$ pixels, $7.75\%$ of sensor) was constructed by extending the Spiger baseline mask:
1. **Beamstop & Baseline Geometry**: Beamstop arm and shadow from [`Start_ide.tiff`](/SAXS_data_reduction/calibration/Start_ide.tiff).
2. **Detector Sentinels**: Overflow pixels ($I_{\text{raw}} \ge 4,294,967,000$).
3. **Dilated Module Pane Gaps**: The 5 horizontal and 2 vertical inter-module gaps of the Dectris Eiger 9M dilated by 2 iterations (`iterations=2`). This covers the pane boundaries and double-sized silicon border pixels (rows 512–552, 1063–1103, 1614–1654, 2165–2205, 2716–2756, and cols 1028–1041, 2068–2081), removing edge effects and pane boundary lines.
4. **Outer Boundary Guard**: 2-pixel margin around the detector perimeter.
5. **Dead Pixels**: 30 pixels with count $\le 0$ or counts $< 25\%$ of local $3 \times 3$ median.
6. **Hot Pixels**: 68 pixels exceeding $7\sigma$ above local $3 \times 3$ median (counts up to $2.3 \times 10^7$).
$$M(x, y) = M_{\text{beamstop}}(x, y) \cup \mathcal{D}_2[M_{\text{gaps}}(x, y)] \cup M_{\text{dead}}(x, y) \cup M_{\text{hot}}(x, y) \cup M_{\text{sat}}(x, y)$$
The resulting mask is saved in [`calibration/Start_rigorous_mask.tiff`](/SAXS_data_reduction/calibration/Start_rigorous_mask.tiff)

### 2. Monitor flux normalization and transmission correction (pulse pileup physics)
Incident photon flux fluctuations are scaled using the Keithley ion chamber counter $I_0$. Transmission factors $T$ and relative sample transmission $T_{\text{rel}}$ are computed from transmitted beam diode readings ($\text{roi3}$):
$$T_{\text{sample}} = \frac{\text{roi3}_{\text{sample}} \cdot t_{\text{sec}}}{\text{ltime} \cdot I_{0, \text{sample}}}, \quad T_{\text{rel}} = \frac{T_{\text{sample}}}{T_{\text{bkg}}}$$
$$\sigma_{T_{\text{rel}}} = T_{\text{rel}} \sqrt{\left(\frac{\sigma_{T, \text{sam}}}{T_{\text{sam}}}\right)^2 + \left(\frac{\sigma_{T, \text{bkg}}}{T_{\text{bkg}}}\right)^2}, \quad \frac{\sigma_T}{T} = \sqrt{\frac{1}{\text{roi3}} + 0.02^2}$$

> **Detector physics: ROI3 livetime and pulse pileup correction**  
> $\text{roi3}$ is the integrated intensity of the transmitted beam measured by an energy-dispersive XRF detector / multi-channel analyzer (MCA). At high photon count rates, incoming pulses overlap within the electronic shaping time (pulse pileup), rendering the hardware temporarily dead ($t_{\text{dead}} = t_{\text{sec}} - t_{\text{live}}$). In our beamtime, Scan #184 had $26.68\%$ dead time ($t_{\text{live}} = 7.33\text{ s}$ out of $10\text{ s}$), whereas Background #63 had $37.50\%$ dead time ($t_{\text{live}} = 9.37\text{ s}$ out of $15\text{ s}$) due to higher transmitted flux through the empty capillary. Dividing by $t_{\text{live}}$ ($\text{Rate}_{\text{ROI3}} = \text{roi3} / t_{\text{live}}$) recovers the true incoming photon rate independent of whether the system counted for longer or shorter effective time due to pileup.


### 3. Quantitative reduction: 1D subtraction preceded by integration
Azimuthal radial integration is executed directly on the masked raw 2D detector patterns before subtraction, preserving pure Poisson counting statistics ($\sigma = \sqrt{I}$) and avoiding negative-count artifacts in radial binning:
$$I_{\text{sam}}(q) = \text{integrate1d}(I_{\text{sample,raw}}), \quad I_{\text{bkg}}(q) = \text{integrate1d}(I_{\text{bkg,raw}})$$
Profiles are subsequently normalized by monitor and relative transmission in 1D, and subtracted:
$$I_{\text{sam,norm}}(q) = \frac{I_{\text{sam}}(q)}{I_{0, \text{sample}} \cdot T_{\text{rel}}}, \quad I_{\text{bkg,norm}}(q) = \frac{I_{\text{bkg}}(q)}{I_{0, \text{bkg}}}$$
$$I_{\text{sub}}(q) = K_{\text{std}} \left[ I_{\text{sam,norm}}(q) - I_{\text{bkg,norm}}(q) \right]$$
where $K_{\text{std}} = 385.2002\ \mathrm{cm}^{-1}$ is the glassy carbon standard factor for absolute intensity calibration. (2D subtracted frames $I_{\text{sub}}(x, y)$ are generated strictly for qualitative visual verification of parasitic scatter removal).

#### Empty beamline background protocol
The empty beamline background (air and instrument parasitic scatter without a capillary, Scan #47 `AirGlassy_000047`) is **inherently accounted for within the capillary buffer background** (Scan #63 `CapillaryTop`). The capillary sits directly in the beamline path and captures both borosilicate glass scatter and transmitted empty beamline air scatter: $I_{\text{cap}}(q) = I_{\text{glass}}(q) + T_{\text{cap}} I_{\text{air}}(q)$. Therefore, subtracting the capillary background inherently removes the empty beamline background. Subtracting the empty beamline background a second time would cause unphysical negative intensities at intermediate $q$ (double-subtraction error).


### 4. Propagated uncertainty analysis
#### 1D analytical variance propagation (Spiger `integrator20.py`):
$$\sigma_{\text{sub}}^2(q) = K_{\text{std}}^2 \left[ \sigma_{\text{sam,norm}}^2(q) + \sigma_{\text{bkg,norm}}^2(q) \right] + \sigma_{K_{\text{std}}}^2 \left[ I_{\text{sam,norm}}(q) - I_{\text{bkg,norm}}(q) \right]^2$$
$$\sigma_{\text{sam,norm}}^2(q) = \underbrace{\left( \frac{\sigma_{\text{sam}}(q)}{I_{0, \text{sam}} T_{\text{rel}}} \right)^2}_{\text{Sample Poisson counting}} + \underbrace{\left( \frac{I_{\text{sam}}(q) \sigma_{T_{\text{rel}}}}{I_{0, \text{sam}} T_{\text{rel}}^2} \right)^2}_{\text{Relative transmission error}} + \underbrace{\left( \frac{I_{\text{sam}}(q) \sigma_{I_{0, \text{sam}}}}{T_{\text{rel}} I_{0, \text{sam}}^2} \right)^2}_{\text{Sample monitor fluctuation}}$$
$$\sigma_{\text{bkg,norm}}^2(q) = \underbrace{\left( \frac{\sigma_{\text{bkg}}(q)}{I_{0, \text{bkg}}} \right)^2}_{\text{Background Poisson counting}} + \underbrace{\left( \frac{I_{\text{bkg}}(q) \sigma_{I_{0, \text{bkg}}}}{I_{0, \text{bkg}}^2} \right)^2}_{\text{Background monitor fluctuation}}$$

#### 2D spatial uncertainty and SNR mapping (diagnostic):
The pixel variance $\sigma^2(x, y)$ propagates seven independent components across the detector face for spatial diagnostic inspection and pixel signal-to-noise mapping ($\text{SNR}(x, y) = |I_{\text{sub}}(x, y)| / \sigma(x, y)$).


### 5. Azimuthal Integration, Sector Slicing & Cake Transformation
Using `pyFAI` CSR Cython algorithms with solid-angle and polarization corrections:
- **1D Profile**: Azimuthal integration over $0^\circ \le \phi \le 360^\circ$ into $q = \frac{4\pi}{\lambda}\sin\theta$ ($2,150$ radial bins from $0.089\ \mathrm{nm}^{-1}$ to $42.08\ \mathrm{nm}^{-1}$).
- **Azimuthal Sectors**: Meridian ($45^\circ \le \phi \le 135^\circ$) and Equatorial ($-45^\circ \le \phi \le 45^\circ$), integrated independently for sample and background before subtraction.
- **2D Caking**: Transformation to $I(q, \chi)$ ($400$ radial $\times 360$ azimuthal bins), integrated independently and subtracted.

---

### HDF5 Reduced Data Schema (`MultiRed_All.hdf5`)
Each measurement frame is stored as an individual HDF5 group `Iq_XXXXXX`:
- **`profile` dataset**: Shape `(2150, 4)` float64 array:
  - Column 0: Scattering vector $q\ [\mathrm{nm}^{-1}]$
  - Column 1: Calibrated absolute differential scattering cross-section $\frac{d\Sigma}{d\Omega}(q)\ [\mathrm{cm}^{-1}]$
  - Column 2: Propagated $1\sigma_I(q)$ uncertainty $[\mathrm{cm}^{-1}]$
  - Column 3: Instrumental resolution / $q$-smearing $\Delta q\ [\mathrm{nm}^{-1}]$
- **Group Attributes**:
  - `SPEC Scan - Data`: Integer scan number in SPEC log
  - `Epoch - Data`: Unix timestamp of the acquisition
  - `Transmission - Data`: Measured transmission factor and uncertainty
  - `Monitor - Data`: Incident beam ion chamber counts $I_0$
  - `Seconds - Data`: Exposure time in seconds

---

## Reproducibility & Execution Guide

### 1. Environment Setup
Create and activate a Python virtual environment, then install dependencies:
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Single-Scan Data Reduction & Figure Generation
Run the reduction pipeline on the primary frame (Scan #184 vs Background #63):
```bash
python3 saxs_reduction_pipeline_demo.py --scan 184 --frame 1 --bkg 63
```
*Generates Step 1 to Step 6 figures, 2D uncertainty and SNR maps, and the multi-panel overview figure in `publication_figures/`.*

### 3. Execute Full Pipeline Suite
```bash
python3 saxs_reduction_pipeline_demo.py --all
```

---

## Interactive Report

The report is provided in [`saxs_data_reduction_report.html`](/SAXS_data_reduction/saxs_data_reduction_report.html). It includes:
- Mathematical derivations and processing steps.
- Figure modal viewers with zoom.
- Uncertainty budget breakdown table.
- Dark/Light mode toggle.
- Links to data files and reproduction commands.

To view the report, open `saxs_data_reduction_report.html` in a web browser:
```bash
xdg-open saxs_data_reduction_report.html
```

---

## Data Governance & Provenance

- **Storage**: All files within this directory are physical data copies without symlinks (`find . -type l` returns `0`).
- **Archive Format**: Compliant with scientific open-access repositories (Zenodo, Materials Commons, OSF). See [`METADATA.json`](/SAXS_data_reduction/METADATA.json) for machine-readable JSON-LD metadata.
- **License**: Creative Commons Attribution 4.0 International (CC BY 4.0) for data and documentation; MIT License for analysis scripts.

---

## Directory Structure & Data Dictionary

The tree below shows the files tracked in Git. `<repository>` denotes the checkout directory, whose name may vary. Intermediate raw-data files are abbreviated with `...`; local environments, caches, and generated files that are not tracked are omitted.

```text
<repository>/
├── .gitignore
├── DEV_NOTES.md
├── README.md
├── experiment_control/
│   ├── basic_commands.py
│   ├── chemistry_gui.py
│   ├── data_logger.py
│   ├── exp_recipe.py
│   ├── exp_topology.py
│   ├── Longer.py
│   ├── magnetic_stirrer.py
│   ├── simulated_exp.py
│   ├── synthesis_devices.py
│   └── validation.py
├── pictures/
│   ├── Flow-Through-setup_horizontal.png
│   └── Flow-Through-setup_horizontal_boxes.png
└── SAXS_data_reduction/
    ├── .gitattributes
    ├── .gitignore
    ├── generate_empty_beamline_plot.py
    ├── LICENSE
    ├── METADATA.json
    ├── requirements.txt
    ├── saxs_data_reduction_report.html
    ├── saxs_reduction_pipeline_demo.py
    ├── calibration/
    │   ├── calib.poni
    │   ├── Start.spig
    │   ├── Start_calibration.hdf5
    │   ├── Start_ide.tiff
    │   └── Start_rigorous_mask.tiff
    ├── metadata/
    │   ├── macros/
    │   │   ├── Tomasz_March_2026_FlowTop.mac
    │   │   ├── Tomasz_March_2026_FlowTop_restart.mac
    │   │   └── Tomasz_March_2026_Quartz.mac
    │   └── spec_files/
    │       └── ML_18keV_17th_March_2026.dat
    ├── publication_figures/
    │   ├── Figure_SAXS_Reduction_Pipeline.pdf
    │   ├── Figure_SAXS_Reduction_Pipeline.png
    │   ├── step1_raw_2d_detector.pdf
    │   ├── step1_raw_2d_detector.png
    │   ├── step2_mask_application.pdf
    │   ├── step2_mask_application.png
    │   ├── step3_monitor_normalization.pdf
    │   ├── step3_monitor_normalization.png
    │   ├── step4_background_subtraction_2d.pdf
    │   ├── step4_background_subtraction_2d.png
    │   ├── step4_capillary_subtraction_1d.pdf
    │   ├── step4_capillary_subtraction_1d.png
    │   ├── step4b_uncertainty_and_snr_2d.pdf
    │   ├── step4b_uncertainty_and_snr_2d.png
    │   ├── step4c_empty_beamline_background.pdf
    │   ├── step4c_empty_beamline_background.png
    │   ├── step5_azimuthal_cake_plot.pdf
    │   ├── step5_azimuthal_cake_plot.png
    │   ├── step6_1d_integrated_profiles.pdf
    │   ├── step6_1d_integrated_profiles.png
    │   ├── step7_time_series_evolution_184_to_292.pdf
    │   └── step7_time_series_evolution_184_to_292.png
    ├── raw_data/
    │   ├── background_scan063/
    │   │   ├── CapillaryTop_000063_data_000001.h5
    │   │   ├── ...
    │   │   └── CapillaryTop_000063_data_000012.h5
    │   └── sample_scan184/
    │       ├── LUKU2026030601PF_000184_data_000001.h5
    │       ├── ...
    │       └── LUKU2026030601PF_000184_data_000056.h5
    └── reduced_data/
        ├── Exp2_1/
        │   ├── Diffraction/
        │   │   └── HDF5/
        │   │       ├── MultiRed_All/
        │   │       │   └── MultiRed_All.hdf5
        │   │       ├── MultiRed_Equatorial/
        │   │       │   └── MultiRed_Equatorial.hdf5
        │   │       └── MultiRed_Meridian/
        │   │           └── MultiRed_Meridian.hdf5
        │   └── Transmission/
        │       └── Txt/
        │           └── Transmission.txt
        └── Exp2_2/
            ├── Diffraction/
            │   └── HDF5/
            │       ├── MultiRed_All/
            │       │   └── MultiRed_All.hdf5
            │       ├── MultiRed_Equatorial/
            │       │   └── MultiRed_Equatorial.hdf5
            │       └── MultiRed_Meridian/
            │           └── MultiRed_Meridian.hdf5
            └── Transmission/
                └── Txt/
                    └── Transmission.txt
```

Descriptions are listed separately to keep the tree readable across Markdown viewers. Paths in the SAXS table are relative to `SAXS_data_reduction/`.

| Repository path | Purpose |
| :--- | :--- |
| `README.md` | Hardware-control documentation, SAXS workflow, and repository reference. |
| `DEV_NOTES.md` | Development and maintenance notes. |
| `.gitignore` | Exclusion rules for untracked local files. |
| `experiment_control/` | Device drivers, topology and recipe execution, GUI, logging, validation, and simulation. See [Software architecture](#software-architecture) for individual module descriptions. |
| `pictures/` | Flow-through setup illustrations used in the documentation. |
| `SAXS_data_reduction/` | SAXS analysis scripts, experimental data, calibration files, and publication outputs. |

| SAXS path | Purpose |
| :--- | :--- |
| `.gitattributes` | Git attributes for files in the SAXS subtree. |
| `.gitignore` | Additional exclusion rules for local SAXS files. |
| `LICENSE` | Licensing terms for the SAXS materials. |
| `METADATA.json` | Machine-readable dataset metadata and provenance. |
| `requirements.txt` | Python dependencies with minimum version requirements. |
| `saxs_reduction_pipeline_demo.py` | Data-reduction demonstration and figure generation. |
| `generate_empty_beamline_plot.py` | Additional figure generation for the empty-beamline background comparison. |
| `saxs_data_reduction_report.html` | Interactive report describing the reduction workflow and results. |
| `metadata/spec_files/` | SPEC acquisition log with scan metadata, counters, and motor positions. |
| `metadata/macros/` | SPEC macros for flow-through acquisition, restart, and quartz measurements. |
| `calibration/` | Detector geometry (`calib.poni`), Spiger project (`Start.spig`), TIFF masks, and HDF5 calibration data. |
| `raw_data/sample_scan184/` | Sample scan #184: 56 HDF5 files numbered `000001` through `000056`. These are file counts, not a count of detector frames. |
| `raw_data/background_scan063/` | Capillary background scan #63: 12 HDF5 files numbered `000001` through `000012`. These are file counts, not a count of detector frames. |
| `reduced_data/Exp2_1/` and `reduced_data/Exp2_2/` | Reduced diffraction data and transmission tables for the two experimental series. |
| `reduced_data/Exp2_*/Diffraction/HDF5/` | HDF5 profiles for full azimuthal integration (`MultiRed_All`), the equatorial sector (`MultiRed_Equatorial`), and the meridian sector (`MultiRed_Meridian`). Each subdirectory contains its correspondingly named HDF5 file. |
| `reduced_data/Exp2_*/Transmission/Txt/Transmission.txt` | Transmission tables for the corresponding experimental series. |
| `publication_figures/` | PDF and PNG figures covering the reduction pipeline, background comparisons, uncertainty analysis, and time-series evolution. |

`Exp2_*` in the table refers to both `Exp2_1` and `Exp2_2`.
