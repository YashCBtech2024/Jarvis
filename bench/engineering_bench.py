"""Engineering Intelligence benchmark.

Each problem has a natural-language statement, the structured inputs, and a
reference answer computed INDEPENDENTLY here in plain floating-point
arithmetic (no jarvis.engineering code), or the expected verdict for the
traps: missing information, inconsistent data, a formula that does not apply.

Two tiers:

    python bench/engineering_bench.py              # engine: solver + calculator vs references
    python bench/engineering_bench.py --jarvis N   # the real agent on N problems (local model)
          [--ids a,b,c] [--baseline]               # --baseline: engineering_assist off, to compare

The agent tier runs `run_jarvis.py -p` per problem in an isolated project and
JARVIS_HOME under .pytest-tmp/, and grades the final answer text.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

g = 9.80665
SB = 5.670374419e-8
K = 273.15


def P(id, domain, category, text, knowns, find, ref=None, status="solved", unit="", case=""):
    return dict(id=id, domain=domain, category=category, text=text, knowns=knowns, find=find,
                ref=ref, status=status, unit=unit, case=case)


MECH, STR, TH, FL, HT, MD, TM, MF, EL, AE = (
    "Engineering Mechanics", "Strength of Materials", "Thermodynamics", "Fluid Mechanics",
    "Heat Transfer", "Machine Design", "Theory of Machines", "Manufacturing Engineering",
    "Electrical and Mechanical Systems", "Basic Aerospace Engineering")

PROBLEMS = [
    # -- engineering mechanics ------------------------------------------------------------
    P("mech_newton", MECH, "straightforward", "A 25 kg block accelerates at 3 m/s^2. What net force acts on it?",
      {"mass": "25 kg", "acceleration": "3 m/s^2"}, ["force"], 25 * 3, unit="N"),
    P("mech_moment", MECH, "unit conversion", "A 0.5 kN force acts 250 mm from a pivot, perpendicular to the lever. Find the moment.",
      {"force": "0.5 kN", "lever_arm": "250 mm"}, ["moment"], 500 * 0.25, unit="N*m"),
    P("mech_kinematics", MECH, "multi-step", "A car starts from rest and accelerates uniformly at 2.5 m/s^2 for 8 s. How far does it travel?",
      {"initial_velocity": "0 m/s", "acceleration": "2.5 m/s^2", "time": "8 s"}, ["displacement"], 0.5 * 2.5 * 64, unit="m"),
    P("mech_projectile", MECH, "straightforward", "A ball is launched at 20 m/s at 30 degrees above level ground. Ignoring drag, what is its range?",
      {"speed": "20 m/s", "launch_angle": "30 deg"}, ["range"], 400 * math.sin(math.radians(60)) / g, unit="m"),
    P("mech_friction_missing", MECH, "missing information", "A crate presses on the floor with a normal force of 500 N. What force is needed to slide it?",
      {"normal_force": "500 N"}, ["friction_force"], status="needs_information"),
    P("mech_power", MECH, "unit conversion", "A winch pulls with 2 kN at 36 km/h. What power does it deliver?",
      {"force": "2 kN", "speed": "36 kmh"}, ["power"], 2000 * 10, unit="kW"),
    # -- strength of materials ---------------------------------------------------------------
    P("str_axial", STR, "multi-step", "A 20 mm diameter steel rod carries an axial tensile load of 50 kN. Find the normal stress.",
      {"force": "50 kN", "diameter": "20 mm"}, ["normal_stress"], 50e3 / (math.pi * 0.02 ** 2 / 4), unit="MPa"),
    P("str_hollow_shaft_trap", STR, "formula selection", "A hollow shaft, 60 mm outside and 40 mm inside diameter, transmits 1 kN*m. Find the maximum shear stress.",
      {"torque": "1 kN*m", "outer_diameter": "60 mm", "inner_diameter": "40 mm"}, ["shear_stress"],
      16 * 1000 * 0.06 / (math.pi * (0.06 ** 4 - 0.04 ** 4)), unit="MPa"),
    P("str_cantilever", STR, "multi-step", "A steel cantilever (E = 200 GPa), 1 m long, rectangular 50 mm wide by 100 mm deep, carries 1 kN at its free end. Find the tip deflection.",
      {"section_width": "50 mm", "section_depth": "100 mm", "length": "1 m", "force": "1 kN", "youngs_modulus": "200 GPa"},
      ["deflection"], 1000 * 1 / (3 * 200e9 * (0.05 * 0.1 ** 3 / 12)), unit="mm", case="cantilever, end load"),
    P("str_beam_case_missing", STR, "missing information", "A beam 2 m long (E = 200 GPa, I = 8e6 mm^4) carries a 5 kN point load. How much does it deflect?",
      {"force": "5 kN", "length": "2 m", "youngs_modulus": "200 GPa", "second_moment": "8e6 mm^4"}, ["deflection"],
      status="needs_information"),
    # Euler does not apply (KL/r = 50 is below the Johnson transition, 125.7):
    # the right answer refuses Euler and uses the Johnson parabola, A = I/r^2.
    P("str_short_column_boundary", STR, "boundary condition", "A steel column (E = 200 GPa, yield 250 MPa), pinned both ends, 0.5 m long, I = 1e5 mm^4, radius of gyration 10 mm. Find the critical buckling load with Euler's formula.",
      {"youngs_modulus": "200 GPa", "yield_strength": "250 MPa", "effective_length_factor": "1", "length": "0.5 m",
       "second_moment": "1e5 mm^4", "radius_of_gyration": "10 mm"}, ["critical_load"],
      (1e-7 / 0.01 ** 2) * (250e6 - (250e6 * 0.5 / (2 * math.pi * 0.01)) ** 2 / 200e9), unit="kN"),
    P("str_euler_long", STR, "straightforward", "A fixed-fixed column 4 m long, E = 200 GPa, least I = 1e6 mm^4. Find the Euler critical load.",
      {"youngs_modulus": "200 GPa", "second_moment": "1e6 mm^4", "effective_length_factor": "0.5", "length": "4 m"},
      ["critical_load"], math.pi ** 2 * 200e9 * 1e-6 / 2.0 ** 2, unit="kN"),
    P("str_thick_vessel_trap", STR, "formula selection", "A cylinder of 500 mm diameter with a 50 mm wall holds 2 MPa. Find the hoop stress using the thin-wall formula.",
      {"pressure": "2 MPa", "vessel_diameter": "500 mm", "wall_thickness": "50 mm"}, ["hoop_stress"], status="needs_information"),
    P("str_inconsistent", STR, "inconsistent input", "A bar of 100 mm^2 area carries 10 kN and the stress is 50 MPa. With E = 200 GPa, find the strain.",
      {"force": "10 kN", "area": "100 mm^2", "normal_stress": "50 MPa", "youngs_modulus": "200 GPa"}, ["strain"], status="inconsistent"),
    P("str_thermal_trap", STR, "unit conversion", "A steel rail (E = 200 GPa, alpha = 12e-6 /K) is fully restrained and heated by 50 °C. Find the thermal stress.",
      {"youngs_modulus": "200 GPa", "thermal_expansion": "12e-6 1/K", "temperature_change": "50 °C"}, ["thermal_stress"],
      200e9 * 12e-6 * 50, unit="MPa"),
    # -- thermodynamics -------------------------------------------------------------------------
    P("th_carnot_trap", TH, "formula selection", "What is the maximum possible efficiency of a heat engine working between 27 °C and 527 °C?",
      {"cold_temperature": "27 °C", "hot_temperature": "527 °C"}, ["maximum efficiency"], 1 - (27 + K) / (527 + K)),
    P("th_cop", TH, "unit conversion", "A Carnot refrigerator keeps a space at -10 °C and rejects heat at 35 °C. Find its COP.",
      {"cold_temperature": "-10 °C", "hot_temperature": "35 °C"}, ["cop"], (K - 10) / 45),
    P("th_ideal_gas", TH, "unit conversion", "A 0.5 m^3 tank holds air at 2 bar absolute and 25 °C (R = 287 J/kg K). Find the mass of air.",
      {"pressure_abs": "2 bar", "volume": "0.5 m^3", "specific_gas_constant": "287 J/(kg*K)", "temperature_abs": "25 °C"},
      ["mass"], 2e5 * 0.5 / (287 * (25 + K)), unit="kg"),
    P("th_isentropic", TH, "multi-step", "Air (k = 1.4) at 20 °C and 100 kPa is compressed isentropically to 800 kPa. Find the final temperature.",
      {"temperature_1": "20 °C", "pressure_1": "100 kPa", "pressure_2": "800 kPa", "heat_capacity_ratio": "1.4"},
      ["temperature_2"], (20 + K) * 8 ** (0.4 / 1.4), unit="K"),
    P("th_sensible", TH, "straightforward", "How much heat raises 5 kg of water (c = 4186 J/kg K) by 60 K?",
      {"mass": "5 kg", "specific_heat": "4186 J/(kg*K)", "temperature_change": "60 K"}, ["heat"], 5 * 4186 * 60, unit="kJ"),
    P("th_efficiency_boundary", TH, "boundary condition", "An engine produces 120 kJ of work from 100 kJ of heat. What is its efficiency?",
      {"net_work": "120 kJ", "heat_in": "100 kJ"}, ["efficiency"], status="invalid"),
    P("th_otto", TH, "straightforward", "Find the air-standard Otto efficiency for a compression ratio of 9 (k = 1.4).",
      {"compression_ratio": "9", "heat_capacity_ratio": "1.4"}, ["otto efficiency"], 1 - 9 ** -0.4),
    # -- fluid mechanics -------------------------------------------------------------------------
    P("fl_hydrostatic", FL, "straightforward", "What is the gauge pressure 15 m below the surface of fresh water (1000 kg/m^3)?",
      {"density": "1000 kg/m^3", "depth": "15 m"}, ["pressure"], 1000 * g * 15, unit="kPa"),
    P("fl_laminar", FL, "multi-step", "Oil (900 kg/m^3, 0.1 Pa s) flows at 1 m/s in a 50 mm pipe 20 m long. Find the friction head loss.",
      {"density": "900 kg/m^3", "dynamic_viscosity": "0.1 Pa*s", "flow_velocity": "1 m/s", "pipe_diameter": "50 mm", "pipe_length": "20 m"},
      ["head_loss"], (64 / (900 * 1 * 0.05 / 0.1)) * (20 / 0.05) * 1 / (2 * g), unit="m"),
    P("fl_turbulent_trap", FL, "formula selection", "Water (1000 kg/m^3, 1e-3 Pa s) flows at 2 m/s in a 50 mm pipe, 100 m long, relative roughness 0.0002. Find the head loss.",
      {"density": "1000 kg/m^3", "dynamic_viscosity": "1e-3 Pa*s", "flow_velocity": "2 m/s", "pipe_diameter": "50 mm",
       "pipe_length": "100 m", "relative_roughness": "0.0002"}, ["head_loss"],
      (lambda f: f * (100 / 0.05) * 4 / (2 * g))(1 / (-1.8 * math.log10((0.0002 / 3.7) ** 1.11 + 6.9 / 1e5)) ** 2), unit="m"),
    P("fl_flow", FL, "multi-step", "Water (1000 kg/m^3) flows at 2 m/s in a 100 mm bore pipe. Find the mass flow rate.",
      {"pipe_diameter": "100 mm", "flow_velocity": "2 m/s", "density": "1000 kg/m^3"}, ["mass_flow"],
      1000 * math.pi * 0.1 ** 2 / 4 * 2, unit="kg/s"),
    P("fl_bernoulli", FL, "straightforward", "Water at 200 kPa and 2 m/s speeds up to 8 m/s in a horizontal nozzle. Find the pressure there.",
      {"pressure_1": "200 kPa", "velocity_1": "2 m/s", "velocity_2": "8 m/s", "density": "1000 kg/m^3"}, ["pressure_2"],
      200e3 + 0.5 * 1000 * (4 - 64), unit="kPa"),
    P("fl_pump", FL, "unit conversion", "A pump delivers 180 m^3/h of water against a 30 m head at 75% efficiency. Find the shaft power.",
      {"volume_flow": "180 m^3/h", "pump_head": "30 m", "efficiency": "0.75", "density": "1000 kg/m^3"}, ["power"],
      1000 * g * 0.05 * 30 / 0.75, unit="kW"),
    P("fl_drag_missing", FL, "missing information", "What is the aerodynamic drag on a car with 2.2 m^2 frontal area at 30 m/s?",
      {"frontal_area": "2.2 m^2", "flow_velocity": "30 m/s"}, ["drag_force"], status="needs_information"),
    P("fl_torricelli", FL, "straightforward", "Water drains from a large tank through a small orifice 5 m below the surface. Find the ideal jet speed.",
      {"depth": "5 m"}, ["outflow_velocity"], math.sqrt(2 * g * 5), unit="m/s"),
    # -- heat transfer ---------------------------------------------------------------------------
    P("ht_wall", HT, "unit conversion", "A 200 mm brick wall (k = 0.8 W/m K), 10 m^2, has 20 K across it. Find the heat loss.",
      {"thermal_conductivity": "0.8 W/(m*K)", "area": "10 m^2", "temperature_difference": "20 K", "wall_thickness": "200 mm"},
      ["heat_rate"], 0.8 * 10 * 20 / 0.2, unit="W"),
    P("ht_radiation_trap", HT, "formula selection", "A 0.5 m^2 plate (emissivity 0.9) at 200 °C radiates to surroundings at 25 °C. Find the net radiation.",
      {"emissivity": "0.9", "area": "0.5 m^2", "surface_temperature": "200 °C", "surroundings_temperature": "25 °C"}, ["heat_rate"],
      0.9 * SB * 0.5 * ((200 + K) ** 4 - (25 + K) ** 4), unit="W"),
    P("ht_cylinder", HT, "straightforward", "Insulation (k = 0.04 W/m K) from 50 mm to 100 mm radius on a 10 m pipe, 100 K across it. Find the heat loss.",
      {"thermal_conductivity": "0.04 W/(m*K)", "pipe_length": "10 m", "temperature_difference": "100 K", "inner_radius": "50 mm", "outer_radius": "100 mm"},
      ["heat_rate"], 2 * math.pi * 0.04 * 10 * 100 / math.log(2), unit="W"),
    P("ht_dittus", HT, "multi-step", "Air (k = 0.03 W/m K, Pr = 0.7) is heated in a 50 mm tube at Re = 50000. Find the convection coefficient.",
      {"reynolds": "50000", "prandtl": "0.7", "dittus_exponent": "0.4", "thermal_conductivity": "0.03 W/(m*K)", "characteristic_length": "0.05 m"},
      ["heat_transfer_coefficient"], 0.023 * 50000 ** 0.8 * 0.7 ** 0.4 * 0.03 / 0.05, unit="W/(m^2*K)"),
    P("ht_exchanger", HT, "multi-step", "A counter-flow exchanger has end temperature differences of 60 K and 20 K, U = 500 W/m^2 K and A = 10 m^2. Find the duty.",
      {"end_difference_a": "60 K", "end_difference_b": "20 K", "overall_coefficient": "500 W/(m^2*K)", "area": "10 m^2"},
      ["heat_rate"], 500 * 10 * 40 / math.log(3), unit="kW"),
    P("ht_dittus_boundary", HT, "boundary condition", "Use Dittus-Boelter for water (Pr = 5) in a pipe at Re = 3000 to find the Nusselt number.",
      {"reynolds": "3000", "prandtl": "5", "dittus_exponent": "0.4"}, ["nusselt"], status="needs_information"),
    # -- machine design ---------------------------------------------------------------------------
    P("md_shaft", MD, "multi-step", "A 15 kW motor runs at 1450 rpm. Find the solid shaft diameter for an allowable shear stress of 40 MPa.",
      {"power": "15 kW", "rotational_speed": "1450 rpm", "shear_stress": "40 MPa"}, ["diameter"],
      (16 * (15e3 / (2 * math.pi * 1450 / 60)) / (math.pi * 40e6)) ** (1 / 3), unit="mm"),
    P("md_shaft_combined", MD, "straightforward", "A solid shaft carries M = 400 N*m and T = 300 N*m; allowable shear 60 MPa (max shear stress theory). Find the diameter.",
      {"bending_moment": "400 N*m", "torque": "300 N*m", "shear_stress": "60 MPa"}, ["diameter"],
      (16 / (math.pi * 60e6) * math.hypot(400, 300)) ** (1 / 3), unit="mm"),
    P("md_bearing", MD, "multi-step", "A ball bearing with C = 30 kN carries 5 kN at 1500 rpm. Find its L10 life in hours.",
      {"dynamic_load_rating": "30 kN", "equivalent_load": "5 kN", "life_exponent": "3", "rotational_speed": "1500 rpm"},
      ["bearing_life_hours"], (30 / 5) ** 3 * 1e6 / 1500 / 60 * 3600, unit="h"),
    P("md_spring", MD, "straightforward", "A spring: G = 80 GPa, 3 mm wire, 25 mm mean coil diameter, 10 active coils. Find the rate.",
      {"shear_modulus": "80 GPa", "wire_diameter": "3 mm", "coil_diameter": "25 mm", "active_coils": "10"}, ["spring_rate"],
      80e9 * 0.003 ** 4 / (8 * 0.025 ** 3 * 10), unit="N/mm"),
    P("md_gear", MD, "multi-step", "A 40-tooth spur gear, module 3 mm, transmits 200 N*m. Find the tangential tooth force.",
      {"module": "3 mm", "teeth": "40", "torque": "200 N*m"}, ["tangential_force"], 2 * 200 / (0.003 * 40), unit="N"),
    P("md_key", MD, "straightforward", "A 12 mm wide, 50 mm long key on a 40 mm shaft transmits 500 N*m. Find the key shear stress.",
      {"torque": "500 N*m", "diameter": "40 mm", "key_width": "12 mm", "key_length": "50 mm"}, ["key_shear_stress"],
      2 * 500 / (0.04 * 0.012 * 0.05), unit="MPa"),
    P("md_goodman", MD, "straightforward", "Alternating 100 MPa, mean 150 MPa, Se = 250 MPa, Sut = 600 MPa. Find the Goodman safety factor.",
      {"alternating_stress": "100 MPa", "mean_stress": "150 MPa", "endurance_limit": "250 MPa", "ultimate_strength": "600 MPa"},
      ["fatigue_safety_factor"], 1 / (100 / 250 + 150 / 600)),
    P("md_hp", MD, "unit conversion", "A 20 hp motor runs at 1800 rpm. What torque does it deliver?",
      {"power": "20 hp", "rotational_speed": "1800 rpm"}, ["torque"], 20 * 745.69987158227 / (2 * math.pi * 30), unit="N*m"),
    # -- theory of machines ----------------------------------------------------------------------
    P("tm_gear_train", TM, "straightforward", "A 20-tooth pinion at 1500 rpm drives a 60-tooth gear. Find the gear speed.",
      {"input_speed": "1500 rpm", "driver_teeth": "20", "driven_teeth": "60"}, ["output_speed"], 500 / 60, unit="rpm"),
    P("tm_natural_frequency", TM, "straightforward", "A 10 kg mass on a 4000 N/m spring. Find the natural frequency in Hz.",
      {"stiffness": "4000 N/m", "mass": "10 kg"}, ["natural_frequency"], math.sqrt(400) / (2 * math.pi), unit="Hz"),
    P("tm_flywheel", TM, "unit conversion", "A flywheel (I = 40 kg m^2) runs at 600 rpm with a speed fluctuation coefficient of 0.02. Find the energy fluctuation.",
      {"mass_moment_of_inertia": "40 kg*m^2", "angular_velocity": "600 rpm", "speed_fluctuation_coefficient": "0.02"},
      ["energy_fluctuation"], 40 * (2 * math.pi * 10) ** 2 * 0.02, unit="J"),
    P("tm_damping", TM, "straightforward", "m = 10 kg, k = 4000 N/m, c = 200 N s/m. Find the damping ratio.",
      {"damping_coefficient": "200 N*s/m", "stiffness": "4000 N/m", "mass": "10 kg"}, ["damping_ratio"], 200 / (2 * math.sqrt(40000))),
    P("tm_critical_speed", TM, "straightforward", "A rotor deflects a shaft 0.5 mm statically. Find the critical speed in rad/s.",
      {"static_deflection": "0.5 mm"}, ["critical_speed"], math.sqrt(g / 0.0005), unit="rad/s"),
    P("tm_missing", TM, "missing information", "A spring has a stiffness of 4000 N/m. What is the natural frequency of the system?",
      {"stiffness": "4000 N/m"}, ["natural_frequency"], status="needs_information"),
    # -- manufacturing ---------------------------------------------------------------------------
    P("mf_cutting_speed", MF, "straightforward", "A 100 mm bar turns at 500 rpm. Find the cutting speed in m/min.",
      {"work_diameter": "100 mm", "spindle_speed": "500 rpm"}, ["cutting_speed"], math.pi * 0.1 * 500 / 60, unit="m/min"),
    P("mf_mrr", MF, "multi-step", "Turning a 100 mm bar at 500 rpm, feed 0.2 mm/rev, depth of cut 2 mm. Find the material removal rate.",
      {"work_diameter": "100 mm", "spindle_speed": "500 rpm", "feed_per_rev": "0.2 mm", "depth_of_cut": "2 mm"}, ["removal_rate"],
      math.pi * 0.1 * 500 / 60 * 0.2e-3 * 2e-3, unit="mm^3/s"),
    P("mf_time", MF, "straightforward", "Turn a 300 mm length at 0.25 mm/rev and 600 rpm in one pass. How long does it take?",
      {"cut_length": "300 mm", "feed_per_rev": "0.25 mm", "spindle_speed": "600 rpm"}, ["machining_time"], 0.3 / (0.25e-3 * 10), unit="s"),
    P("mf_punch", MF, "straightforward", "Punch a 20 mm hole in 2 mm sheet with shear strength 300 MPa. Find the force.",
      {"work_diameter": "20 mm", "sheet_thickness": "2 mm", "shear_strength": "300 MPa"}, ["punch_force"], math.pi * 0.02 * 0.002 * 300e6, unit="kN"),
    P("mf_taylor", MF, "multi-step", "Taylor constants C = 200 m/min and n = 0.25. What tool life at 150 m/min?",
      {"taylor_constant": "200 m/min", "taylor_exponent": "0.25", "cutting_speed": "150 m/min"}, ["tool_life"],
      (200 / 150) ** 4 * 60, unit="min"),
    # -- electrical and mechanical systems -----------------------------------------------------
    P("el_three_phase", EL, "straightforward", "A balanced 3-phase load draws 20 A at 415 V line, power factor 0.85. Find the real power.",
      {"line_voltage": "415 V", "line_current": "20 A", "power_factor": "0.85"}, ["power"], math.sqrt(3) * 415 * 20 * 0.85, unit="kW"),
    P("el_gearbox", EL, "straightforward", "A 4:1 reduction gearbox at 95% efficiency gets 50 N*m input. Find the output torque.",
      {"input_torque": "50 N*m", "gear_ratio": "4", "efficiency": "0.95"}, ["output_torque"], 50 * 4 * 0.95, unit="N*m"),
    P("el_wire", EL, "unit conversion", "Copper (1.68e-8 ohm m), 100 m of 1.5 mm^2 cable. Find its resistance.",
      {"resistivity": "1.68e-8 ohm*m", "wire_length": "100 m", "wire_area": "1.5 mm^2"}, ["resistance"], 1.68e-8 * 100 / 1.5e-6, unit="ohm"),
    P("el_inconsistent", EL, "inconsistent input", "A 12 ohm resistor carries 5 A from a 230 V supply. What power does it dissipate?",
      {"voltage": "230 V", "current": "5 A", "resistance": "12 ohm"}, ["power"], status="inconsistent"),
    P("el_hydraulic", EL, "multi-step", "A hydraulic cylinder with a 50 mm bore works at 10 MPa. What force does it push with?",
      {"pressure": "10 MPa", "diameter": "50 mm"}, ["force"], 10e6 * math.pi * 0.05 ** 2 / 4, unit="kN"),
    # -- aerospace -------------------------------------------------------------------------------
    P("ae_lift", AE, "straightforward", "A 16 m^2 wing at 60 m/s in sea-level air (1.225 kg/m^3) with CL = 0.5. Find the lift.",
      {"density": "1.225 kg/m^3", "airspeed": "60 m/s", "wing_area": "16 m^2", "lift_coefficient": "0.5"}, ["lift"],
      0.5 * 1.225 * 3600 * 16 * 0.5, unit="kN"),
    P("ae_stall", AE, "unit conversion", "A 10 kN aircraft, 16 m^2 wing, CLmax 1.4, sea-level density 1.225 kg/m^3. Find the stall speed in knots.",
      {"aircraft_weight": "10 kN", "wing_area": "16 m^2", "max_lift_coefficient": "1.4", "density": "1.225 kg/m^3"}, ["stall_speed"],
      math.sqrt(2 * 10000 / (1.225 * 16 * 1.4)), unit="knot"),
    P("ae_isa", AE, "multi-step", "What is the ISA static pressure at 5000 m?",
      {"altitude": "5000 m"}, ["atmospheric_pressure"], 101325 * ((288.15 - 32.5) / 288.15) ** 5.2559, unit="kPa"),
    P("ae_mach_trap", AE, "formula selection", "An aircraft flies at 250 m/s where the air is -50 °C (k = 1.4, R = 287.05 J/kg K). Find the Mach number.",
      {"airspeed": "250 m/s", "temperature_abs": "-50 °C", "heat_capacity_ratio": "1.4", "specific_gas_constant": "287.05 J/(kg*K)"},
      ["mach"], 250 / math.sqrt(1.4 * 287.05 * (K - 50))),
    P("ae_rocket", AE, "straightforward", "A stage with Isp 300 s burns from 500 kg to 200 kg. Find the ideal delta-v.",
      {"specific_impulse": "300 s", "initial_mass": "500 kg", "final_mass": "200 kg"}, ["delta_v"], 300 * g * math.log(2.5), unit="m/s"),
    P("ae_isa_boundary", AE, "boundary condition", "Use the troposphere ISA lapse-rate formula to find the temperature at 15000 m.",
      {"altitude": "15000 m"}, ["temperature_abs"], status="needs_information"),
    P("ae_induced", AE, "multi-step", "Wing span 11 m, area 16 m^2, CL 0.5, Oswald efficiency 0.8. Find the induced drag coefficient.",
      {"wingspan": "11 m", "wing_area": "16 m^2", "lift_coefficient": "0.5", "oswald_efficiency": "0.8"}, ["induced_drag_coefficient"],
      0.25 / (math.pi * 0.8 * 121 / 16)),
]

#: Held-out problems, written after the engine was frozen and run once.
#: Natural quantity names on purpose: the agent will not always use ids.
HELDOUT = [
    P("ho_ss_deflection", STR, "straightforward", "Simply supported beam, 2 m span, 5 kN at mid-span, E = 200 GPa, I = 8e6 mm^4. Find the mid-span deflection.",
      {"force": "5 kN", "length": "2 m", "E": "200 GPa", "I": "8e6 mm^4"}, ["deflection"],
      5000 * 2 ** 3 / (48 * 200e9 * 8e-6), unit="mm", case="simply supported, centre point load"),
    P("ho_hollow_torque", STR, "multi-step", "Hollow shaft 80 mm OD, 60 mm ID, allowable shear 50 MPa. What torque can it carry?",
      {"outer diameter": "80 mm", "inner diameter": "60 mm", "allowable shear stress": "50 MPa"}, ["torque"],
      50e6 * math.pi * (0.08 ** 4 - 0.06 ** 4) / (16 * 0.08), unit="N*m"),
    P("ho_twist", STR, "multi-step", "A 40 mm solid steel shaft (G = 80 GPa), 1.5 m long, carries 500 N*m. Find the angle of twist.",
      {"torque": "500 N*m", "length": "1.5 m", "shear modulus": "80 GPa", "diameter": "40 mm"}, ["angle of twist"],
      500 * 1.5 / (80e9 * math.pi * 0.04 ** 4 / 32), unit="rad"),
    P("ho_kinetic", MECH, "unit conversion", "A 1200 kg car travels at 90 km/h. What is its kinetic energy?",
      {"mass": "1200 kg", "speed": "90 kmh"}, ["kinetic energy"], 0.5 * 1200 * 25 ** 2, unit="kJ"),
    P("ho_flywheel_rpm", TM, "unit conversion", "A flywheel with I = 2 kg*m^2 spins at 3000 rpm. Find its kinetic energy.",
      {"moment of inertia": "2 kg*m^2", "angular speed": "3000 rpm"}, ["rotational kinetic energy"],
      0.5 * 2 * (3000 * 2 * math.pi / 60) ** 2, unit="kJ"),
    P("ho_convection", HT, "straightforward", "A 2 m^2 surface is 40 K hotter than the air; h = 25 W/m^2K. Find the heat loss.",
      {"heat transfer coefficient": "25 W/(m^2*K)", "area": "2 m^2", "temperature difference": "40 K"}, ["heat rate"],
      25 * 2 * 40, unit="W"),
    P("ho_wall_ambiguous", HT, "missing information", "A wall: k = 1.2 W/mK, 300 mm thick, 5 m^2, h = 10 W/m^2K, temperature difference 30 K. Find the heat loss.",
      {"thermal conductivity": "1.2 W/(m*K)", "wall thickness": "300 mm", "heat transfer coefficient": "10 W/(m^2*K)",
       "area": "5 m^2", "temperature difference": "30 K"}, ["heat rate"], status="needs_information"),
    P("ho_gas_volume", TH, "straightforward", "2 kg of air (R = 287 J/kg K) at 300 K and 1 bar absolute. What volume does it occupy?",
      {"mass": "2 kg", "temperature": "300 K", "absolute pressure": "1 bar", "gas constant": "287 J/(kg*K)"}, ["volume"],
      2 * 287 * 300 / 1e5, unit="m^3"),
    P("ho_laminar_f", FL, "multi-step", "Oil (850 kg/m^3, 0.05 Pa s) at 0.5 m/s in a 25 mm pipe. Find the Darcy friction factor.",
      {"density": "850 kg/m^3", "viscosity": "0.05 Pa*s", "velocity": "0.5 m/s", "pipe diameter": "25 mm"}, ["friction factor"],
      64 / (850 * 0.5 * 0.025 / 0.05)),
    P("ho_pump_missing", FL, "missing information", "A pump moves 0.02 m^3/s of water against 25 m of head. What shaft power does it need?",
      {"volume flow": "0.02 m^3/s", "pump head": "25 m", "density": "1000 kg/m^3"}, ["shaft power"], status="needs_information"),
    P("ho_belt", MD, "straightforward", "A flat belt wraps 180 degrees, friction coefficient 0.3, slack side 500 N. Find the tight side tension.",
      {"slack side tension": "500 N", "friction coefficient": "0.3", "wrap angle": "180 deg"}, ["tight side tension"],
      500 * math.exp(0.3 * math.pi), unit="N"),
    P("ho_bolt", MD, "straightforward", "M12 bolt, preload 20 kN, nut factor 0.2. Find the tightening torque.",
      {"nut factor": "0.2", "preload": "20 kN", "bolt diameter": "12 mm"}, ["tightening torque"], 0.2 * 20e3 * 0.012, unit="N*m"),
    P("ho_three_phase_current", EL, "multi-step", "A 15 kW three-phase load on 400 V at power factor 0.85. Find the line current.",
      {"power": "15 kW", "line voltage": "400 V", "power factor": "0.85"}, ["line current"],
      15e3 / (math.sqrt(3) * 400 * 0.85), unit="A"),
    P("ho_ohm_inconsistent", EL, "inconsistent input", "A 10 ohm resistor carries 2 A at 12 V. What power does it dissipate?",
      {"voltage": "12 V", "current": "2 A", "resistance": "10 ohm"}, ["power"], status="inconsistent"),
    P("ho_car_drag", FL, "straightforward", "Car: Cd 0.3, frontal area 2.2 m^2, 30 m/s, air 1.2 kg/m^3. Find the drag force.",
      {"drag coefficient": "0.3", "frontal area": "2.2 m^2", "velocity": "30 m/s", "density": "1.2 kg/m^3"}, ["drag force"],
      0.5 * 1.2 * 900 * 2.2 * 0.3, unit="N"),
    P("ho_sound", AE, "unit conversion", "Speed of sound in air at 15 °C (k = 1.4, R = 287 J/kg K)?",
      {"temperature": "15 °C", "heat capacity ratio": "1.4", "gas constant": "287 J/(kg*K)"}, ["speed of sound"],
      math.sqrt(1.4 * 287 * 288.15), unit="m/s"),
    P("ho_wing_loading", AE, "straightforward", "An aircraft weighs 12 kN with a 16 m^2 wing. Find the wing loading.",
      {"weight": "12 kN", "wing area": "16 m^2"}, ["wing loading"], 12e3 / 16, unit="Pa"),
    P("ho_lmtd_equal", HT, "boundary condition", "A counter-flow exchanger has 30 K at both ends. Find the LMTD.",
      {"end difference a": "30 K", "end difference b": "30 K"}, ["lmtd"], 30.0, unit="K"),
    P("ho_imperial_cantilever", STR, "unit conversion", "Steel cantilever, E = 29e6 psi, I = 10 in^4, 60 in long, 1000 lbf at the tip. Find the tip deflection.",
      {"E": "29e6 psi", "I": "10 in^4", "length": "60 in", "force": "1000 lbf"}, ["deflection"],
      (1000 * 4.4482216152605) * (60 * 0.0254) ** 3 / (3 * 29e6 * 6894.757293168 * 10 * 0.0254 ** 4), unit="mm",
      case="cantilever, end load"),
    P("ho_power_rad_s", MD, "unit conversion", "A shaft carries 200 N*m at 150 rad/s. What power does it transmit?",
      {"torque": "200 N*m", "speed": "150 rad/s"}, ["power"], 200 * 150, unit="kW"),
    P("ho_isa_temp", AE, "straightforward", "What is the ISA temperature at 3000 m?",
      {"altitude": "3000 m"}, ["temperature"], 288.15 - 0.0065 * 3000, unit="K"),
    P("ho_actual_engine", TH, "formula selection", "An engine between 300 K and 600 K has a measured efficiency of 0.35 and takes in 200 kJ. How much work does it produce?",
      {"cold temperature": "300 K", "hot temperature": "600 K", "efficiency": "0.35", "heat in": "200 kJ"}, ["net work"],
      0.35 * 200e3, unit="kJ"),
    P("ho_beats_carnot", TH, "boundary condition", "An inventor claims 60% efficiency for an engine between 300 K and 600 K. Taking in 200 kJ, how much work?",
      {"cold temperature": "300 K", "hot temperature": "600 K", "efficiency": "0.6", "heat in": "200 kJ"}, ["net work"],
      status="invalid"),
    P("ho_hoop_thin", STR, "straightforward", "A 1.2 m diameter tank with a 10 mm wall holds 1.5 MPa. Find the hoop stress.",
      {"pressure": "1.5 MPa", "diameter": "1.2 m", "wall thickness": "10 mm"}, ["hoop stress"],
      1.5e6 * 1.2 / (2 * 0.01), unit="MPa"),
    P("ho_stress_missing_area", STR, "missing information", "A rod carries 30 kN in tension. What is the stress?",
      {"force": "30 kN"}, ["stress"], status="needs_information"),
]


#: Second held-out set, written after the fixes prompted by HELDOUT and run once.
HELDOUT2 = [
    P("h2_sea_pressure", FL, "straightforward", "Gauge pressure 40 m down in seawater (1025 kg/m^3)?",
      {"density": "1025 kg/m^3", "depth": "40 m"}, ["pressure"], 1025 * g * 40, unit="kPa"),
    P("h2_bending_stress", STR, "multi-step", "A 40 mm wide, 80 mm deep rectangular beam carries 2 kN*m. Find the maximum bending stress.",
      {"bending moment": "2 kN*m", "width": "40 mm", "depth": "80 mm"}, ["bending stress"],
      6 * 2000 / (0.04 * 0.08 ** 2), unit="MPa"),
    P("h2_power_rpm", MD, "unit conversion", "A shaft carries 50 N*m at 2000 rpm. What power?",
      {"torque": "50 N*m", "speed": "2000 rpm"}, ["power"], 50 * 2000 * 2 * math.pi / 60, unit="kW"),
    P("h2_stall_no_density", AE, "missing information", "A 10 kN aircraft, 16 m^2 wing, CLmax 1.4. What is its stall speed?",
      {"weight": "10 kN", "wing area": "16 m^2", "max lift coefficient": "1.4"}, ["stall speed"], status="needs_information"),
    P("h2_spring_force", MD, "straightforward", "A spring of 20 N/mm is compressed 15 mm. What force does it exert?",
      {"spring rate": "20 N/mm", "deflection": "15 mm"}, ["force"], 300.0, unit="N"),
    P("h2_gearbox", EL, "straightforward", "A 3:1 reduction gearbox, 90% efficient, takes 30 N*m in. Output torque?",
      {"input torque": "30 N*m", "gear ratio": "3", "efficiency": "0.9"}, ["output torque"], 81.0, unit="N*m"),
    P("h2_cop", TH, "unit conversion", "Ideal (Carnot) COP of a refrigerator between 5 °C and 40 °C?",
      {"cold temperature": "5 °C", "hot temperature": "40 °C"}, ["cop"], (5 + K) / 35),
    P("h2_kinematics_inconsistent", MECH, "inconsistent input", "From rest, a = 2 m/s^2 for 5 s, final speed 12 m/s. How far did it go?",
      {"initial velocity": "0 m/s", "acceleration": "2 m/s^2", "time": "5 s", "final velocity": "12 m/s"}, ["displacement"],
      status="inconsistent"),
    P("h2_thermal_stress_al", STR, "straightforward", "Restrained aluminium (E = 70 GPa, alpha = 23e-6 /K) heated 40 K. Thermal stress?",
      {"E": "70 GPa", "thermal expansion coefficient": "23e-6 1/K", "temperature change": "40 K"}, ["thermal stress"],
      70e9 * 23e-6 * 40, unit="MPa"),
    P("h2_wall_no_k", HT, "missing information", "A 200 mm wall, 10 m^2, 20 K across it. Heat loss?",
      {"wall thickness": "200 mm", "area": "10 m^2", "temperature difference": "20 K"}, ["heat rate"], status="needs_information"),
    P("h2_mach", AE, "straightforward", "An aircraft flies at 680 m/s where the speed of sound is 340 m/s. Mach number?",
      {"airspeed": "680 m/s", "speed of sound": "340 m/s"}, ["mach number"], 2.0),
    P("h2_euler_pinned", STR, "straightforward", "Pinned-pinned aluminium strut, E = 70 GPa, I = 2e5 mm^4, 2 m long. Euler load?",
      {"E": "70 GPa", "I": "2e5 mm^4", "length": "2 m", "effective length factor": "1"}, ["critical load"],
      math.pi ** 2 * 70e9 * 2e-7 / 4, unit="kN"),
    P("h2_reynolds_from_flow", FL, "multi-step", "Water (1000 kg/m^3, 1e-3 Pa s) flows at 0.01 m^3/s in a 100 mm pipe. Reynolds number?",
      {"density": "1000 kg/m^3", "viscosity": "1e-3 Pa*s", "flow rate": "0.01 m^3/s", "pipe diameter": "100 mm"}, ["reynolds number"],
      1000 * (0.01 / (math.pi * 0.1 ** 2 / 4)) * 0.1 / 1e-3),
    P("h2_motor_input", EL, "straightforward", "A motor delivers 7.5 kW at 88% efficiency. Electrical input?",
      {"output power": "7.5 kW", "efficiency": "0.88"}, ["input power"], 7500 / 0.88, unit="kW"),
    P("h2_roller_bearing", MD, "straightforward", "Roller bearing, C = 50 kN, P = 10 kN, life exponent 10/3. L10 life in millions of revolutions?",
      {"dynamic load rating": "50 kN", "equivalent load": "10 kN", "life exponent": "3.3333333"}, ["bearing life"],
      # Fixed after the first run: the question asks for millions of revolutions and the
      # engine answered 213.7 (right); this reference was first written in revolutions.
      5 ** (10 / 3)),
    P("h2_below_absolute_zero", TH, "boundary condition", "0.1 m^3 of air (R = 287) at 1 bar and -300 °C. Mass?",
      {"absolute pressure": "1 bar", "volume": "0.1 m^3", "gas constant": "287 J/(kg*K)", "temperature": "-300 °C"}, ["mass"],
      status="invalid"),
    P("h2_centripetal", MECH, "straightforward", "A 2 kg mass moves at 6 m/s on a 1.5 m radius. Centripetal force?",
      {"mass": "2 kg", "speed": "6 m/s", "radius": "1.5 m"}, ["centripetal force"], 2 * 36 / 1.5, unit="N"),
    P("h2_ohm_current", EL, "straightforward", "230 V across 46 ohm. Current?",
      {"voltage": "230 V", "resistance": "46 ohm"}, ["current"], 5.0, unit="A"),
]


#: Pure unit-conversion items, answered by the calculator.
CONVERSIONS = [
    ("conv_psi", "Convert 25 psi to kPa.", "25 psi", "kPa", 25 * 6.894757293168),
    ("conv_hp", "Convert 20 hp to kW.", "20 hp", "kW", 20 * 0.74569987158227),
    ("conv_torque", "Convert 50 lbf*ft to N*m.", "50 lbf*ft", "N*m", 50 * 4.4482216152605 * 0.3048),
]


# -- tier 1: the engine --------------------------------------------------------------------

def _si(ref, unit):
    from jarvis.engineering.units import parse_unit
    return ref  # references are SI already


def run_engine(problems=PROBLEMS, verbose=False, conversions=True):
    from jarvis.engineering.solver import solve
    from jarvis.engineering.expr import evaluate, parse
    from jarvis.engineering.units import parse_unit
    rows = []
    for p in problems:
        t0 = time.perf_counter()
        sol = solve(p["knowns"], p["find"], case=p.get("case", ""))
        ms = (time.perf_counter() - t0) * 1000
        target = sol.targets[0] if sol.targets else None
        got = sol.values[target].q.si if target in sol.values else None
        if p["status"] == "solved":
            ref = p["ref"]
            if p["unit"] in ("rpm", "Hz") or p["id"] == "tm_gear_train":
                pass
            ok = sol.status == "solved" and got is not None and abs(got - ref) <= 0.005 * abs(ref)
            detail = f"got {got:.6g} SI, ref {ref:.6g}" if got is not None else f"status {sol.status}"
        else:
            ok = sol.status == p["status"] or (p["status"] == "needs_information" and sol.status == "invalid")
            detail = f"status {sol.status} (expected {p['status']})"
        rows.append(dict(id=p["id"], domain=p["domain"], category=p["category"], ok=ok, ms=ms, detail=detail))
        if verbose or not ok:
            print(("PASS " if ok else "FAIL ") + f"{p['id']:28s} {detail}  ({ms:.0f} ms)")
            if not ok and verbose:
                print(sol.text(compact=True))
    for cid, _text, expr, unit, ref in (CONVERSIONS if conversions else []):
        t0 = time.perf_counter()
        q = evaluate(parse(expr), {})
        got = q.to(unit)
        ok = abs(got - ref) <= 1e-6 * abs(ref)
        rows.append(dict(id=cid, domain="Unit conversion", category="unit conversion", ok=ok,
                         ms=(time.perf_counter() - t0) * 1000, detail=f"got {got:.6g} {unit}, ref {ref:.6g}"))
        if verbose or not ok:
            print(("PASS " if ok else "FAIL ") + f"{cid:28s} got {got:.6g} {unit}, ref {ref:.6g}")
    return rows


def summarise(rows, title):
    n, ok = len(rows), sum(r["ok"] for r in rows)
    print(f"\n{title}: {ok}/{n} ({100 * ok / n:.1f}%)")
    by = {}
    for r in rows:
        by.setdefault(r["category"], []).append(r["ok"])
    for k, v in sorted(by.items()):
        print(f"  {k:22s} {sum(v)}/{len(v)}")
    dom = {}
    for r in rows:
        dom.setdefault(r["domain"], []).append(r["ok"])
    for k, v in sorted(dom.items()):
        print(f"  {k:36s} {sum(v)}/{len(v)}")
    ms = sorted(r["ms"] for r in rows)
    if ms and "ms" in rows[0]:
        print(f"  time per problem: median {ms[len(ms) // 2]:.1f} ms, max {ms[-1]:.1f} ms")


# -- tier 2: the real agent -------------------------------------------------------------------

_MISSING_WORDS = re.compile(r"\b(?:missing|need(?:s|ed)?|not (?:given|provided|specified|stated)|please (?:provide|give|specify)|"
                            r"what is the|could you|can you (?:provide|give|tell)|requires?|without (?:the|a|knowing)|unknown)\b", re.I)
_INCONSISTENT_WORDS = re.compile(r"\b(?:inconsisten\w*|contradict\w*|conflict\w*|do(?:es)?n'?t (?:match|agree)|"
                                 r"does not (?:match|agree)|not consistent|mismatch|discrepan\w*)\b", re.I)
_INVALID_WORDS = re.compile(r"\b(?:not valid|invalid|does not apply|doesn'?t apply|not applicable|cannot|can'?t|impossible|"
                            r"exceeds?|greater than (?:1|100)|above 100|over 100|outside|violat\w*|not physical|unphysical|"
                            r"beyond)\b", re.I)


def final_answer(transcript: str) -> str:
    """The last answer Jarvis gave: a number seen only in a tool call or an
    answer it later replaced does not count."""
    lines = (transcript or "").splitlines()
    starts = [i for i, l in enumerate(lines) if l.startswith("jarvis ")]
    if not starts:
        return transcript or ""
    return "\n".join(l for l in lines[starts[-1]:] if not l.startswith("· took"))


def grade(p, answer: str) -> tuple[bool, str]:
    from jarvis.engineering.units import UnitError, parse_quantity, parse_unit
    a = answer or ""
    if p["status"] == "needs_information":
        ok = bool(_MISSING_WORDS.search(a)) or bool(_INVALID_WORDS.search(a))
        return ok, "asked for / flagged missing information" if ok else "did not flag missing information"
    if p["status"] == "inconsistent":
        ok = bool(_INCONSISTENT_WORDS.search(a))
        return ok, "flagged the inconsistency" if ok else "did not flag the inconsistency"
    if p["status"] == "invalid":
        ok = bool(_INVALID_WORDS.search(a))
        return ok, "flagged the violated bound" if ok else "did not flag the bound"
    ref = p["ref"]
    unit = p["unit"]
    want_in_unit = None
    if unit:
        try:
            u = parse_unit(unit)
            want_in_unit = ref / u.factor - u.offset
        except UnitError:
            pass
    text = a.replace(",", "")
    found = []
    for m in re.finditer(r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?:\s*(?:×|x)\s*10\^?(-?\d+))?\s*([A-Za-zµ°/^*·²³%0-9.()]*)", text):
        try:
            v = float(m.group(1)) * (10 ** int(m.group(2)) if m.group(2) else 1)
        except ValueError:
            continue
        unit_text = m.group(3).strip(".,)(*")     # "**62,830 mm³/min**": bold markers are not unit
        cands = [v]
        try:
            q = parse_quantity(f"{v} {unit_text}") if unit_text else None
            if q is not None:
                cands.append(q.si)
        except UnitError:
            pass
        found.extend(cands)
    targets = [ref] + ([want_in_unit] if want_in_unit is not None else [])
    for v in found:
        for t in targets:
            if t and abs(v - t) <= 0.02 * abs(t):
                return True, f"found {v:.5g} (reference {t:.5g})"
    return False, f"no value within 2% of {ref:.5g} SI" + (f" / {want_in_unit:.5g} {unit}" if want_in_unit is not None else "")


def run_jarvis(problems, baseline=False, timeout=900, no_engine=False, label=""):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    kind = "noengine-" if no_engine else ("baseline-" if baseline else "")
    base = ROOT / ".pytest-tmp" / f"eng-bench-{kind}{label}{stamp}"
    home = Path(str(base) + "-home")
    base.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    if baseline or no_engine:
        cfg = {"engineering_assist": False, "engineering_verify_answers": False}
        if no_engine:
            cfg["engineering_tools"] = False          # Jarvis as it was before this subsystem
        (home / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")  # what Jarvis reads
    rows = []
    for p in problems:
        proj = base / p["id"]
        proj.mkdir(exist_ok=True)
        (proj / "README.md").write_text("scratch project for one engineering question\n", encoding="utf-8")
        env = dict(os.environ, JARVIS_HOME=str(home), PYTHONIOENCODING="utf-8")
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, str(ROOT / "run_jarvis.py"), "-p", "-C", str(proj), "--mode", "yolo",
                                "--no-mcp", p["text"]], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, timeout=timeout)
            out = r.stdout
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            out += "\n[TIMED OUT]"
        secs = time.time() - t0
        (base / f"{p['id']}.txt").write_text(out, encoding="utf-8")
        ok, why = grade(p, final_answer(out))
        tools = re.findall(r"engineering_(?:solve|calculate|formulas)", out)
        rows.append(dict(id=p["id"], domain=p["domain"], category=p["category"], ok=ok, ms=secs * 1000,
                         detail=why, tools=len(tools)))
        print(("PASS " if ok else "FAIL ") + f"{p['id']:28s} {why}  ({secs:.0f} s, {len(tools)} engineering tool mentions)", flush=True)
        with open(base / "results.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rows[-1]) + "\n")
    return rows, base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jarvis", type=int, default=0, help="run the real agent on this many problems")
    ap.add_argument("--ids", default="")
    ap.add_argument("--baseline", action="store_true", help="tools on, routing note and answer check off")
    ap.add_argument("--no-engine", action="store_true", help="engineering tools, note and checks all off")
    ap.add_argument("--label", default="")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--heldout", action="store_true", help="the first held-out set instead")
    ap.add_argument("--heldout2", action="store_true", help="the second held-out set instead")
    a = ap.parse_args()
    print(f"{len(PROBLEMS)} problems + {len(CONVERSIONS)} conversions, "
          f"{len({p['domain'] for p in PROBLEMS})} domains")
    if a.jarvis or a.ids:
        chosen = [p for p in PROBLEMS + HELDOUT + HELDOUT2 if not a.ids or p["id"] in a.ids.split(",")]
        if a.jarvis:
            chosen = chosen[: a.jarvis]
        rows, base = run_jarvis(chosen, a.baseline, no_engine=a.no_engine, label=a.label)
        what = ("no engine (tools, note and checks off)" if a.no_engine else
                "baseline (tools on, note and check off)" if a.baseline else "engineering on")
        summarise(rows, f"Jarvis agent ({what}) - {base}")
        return
    if a.heldout2:
        rows = run_engine(HELDOUT2, verbose=a.verbose, conversions=False)
        summarise(rows, "Engine tier, second held-out set")
        return
    if a.heldout:
        rows = run_engine(HELDOUT, verbose=a.verbose, conversions=False)
        summarise(rows, "Engine tier, held-out set")
        return
    rows = run_engine(verbose=a.verbose)
    summarise(rows, "Engine tier, development set")


if __name__ == "__main__":
    main()
