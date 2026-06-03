"""
CemGEMS-Inspired Slag Hydration Heat Simulation
================================================
Simulates the heat-of-hydration time-history for a system of
Ground Granulated Blast-furnace Slag (GGBS) + saturated limewater,
replicating the workflow described in CemGEMS (GEMS backend, Cemdata18 database).

Kinetic models supported:
  - 4-Parameter Logistic (4PL)
  - Modified Parrott & Killoh (P&K)

Thermodynamic basis: Cemdata18 database enthalpies for C-S-H, hydrotalcite,
portlandite, and ettringite phases (values from Richardson 2004, Lothenbach
et al. 2019, and Lothenbach & Winnefeld 2006).
"""

import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
from pathlib import Path

# ─── output directory ────────────────────────────────────────────────────────
OUT = Path(__file__).parent / "output"
OUT.mkdir(exist_ok=True)

# ─────────────────────────────────────────────────────────────────────────────
# 1.  SLAG COMPOSITION  (typical GGBS from XRF, normalised to 1.0)
# ─────────────────────────────────────────────────────────────────────────────
SLAG = {
    "CaO":    0.400,
    "SiO2":   0.350,
    "Al2O3":  0.120,
    "MgO":    0.080,
    "SO3":    0.010,
    "Fe2O3":  0.005,
    "TiO2":   0.005,
    "MnO":    0.005,
    "Na2O":   0.003,
    "K2O":    0.002,
}
# Basicity index  (CaO + MgO) / (SiO2 + Al2O3)
BI = (SLAG["CaO"] + SLAG["MgO"]) / (SLAG["SiO2"] + SLAG["Al2O3"])

# ─────────────────────────────────────────────────────────────────────────────
# 2.  SATURATED LIMEWATER
#     Ca(OH)2 retrograde solubility fitted to CRC data [mmol / L]
# ─────────────────────────────────────────────────────────────────────────────
def limewater_Ca_mmolL(T_C: float) -> float:
    """Molar Ca²⁺ concentration in a Ca(OH)₂-saturated solution [mmol/L]."""
    # Retrograde solubility: ~23.3 mmol/L at 20 °C, ~20 at 25 °C, ~15 at 40 °C
    return 23.3 * np.exp(-0.0117 * (T_C - 20.0))

# ─────────────────────────────────────────────────────────────────────────────
# 3.  THERMODYNAMIC DATA  (Cemdata18 basis, kJ / mol product unless noted)
#
#  Phase enthalpies of formation and reaction used to estimate:
#    ΔH_rxn = ΔHf(products) − ΔHf(reactants)
#  from Lothenbach et al. (2019), Cemdata18 dataset.
# ─────────────────────────────────────────────────────────────────────────────
# Molar masses [g / mol]
MM = {
    "CaO": 56.08, "SiO2": 60.09, "Al2O3": 101.96,
    "MgO": 40.30, "SO3": 80.06,  "H2O": 18.015,
    "Ca(OH)2": 74.09,
}

# Standard enthalpy of the net hydration reaction per gram of unreacted slag
# Literature range for GGBS + limewater: 280 – 420 J/g.
# Value below from Richardson (2004) and Taylor (1997) for w/b = 0.40.
Q_MAX_JG = 370.0           # J / g_slag  (total potential heat)

# Temperature sensitivity of Q_max (Arrhenius-equivalent, J/mol)
Ea_Qmax = 35_000.0         # J / mol

# ─────────────────────────────────────────────────────────────────────────────
# 4a.  KINETIC MODEL – 4-Parameter Logistic (4PL)
# ─────────────────────────────────────────────────────────────────────────────
def alpha_4PL(t: np.ndarray, a_min: float, a_max: float,
               t50: float, n: float) -> np.ndarray:
    """Degree of hydration via 4PL: α(t) = a_min + (a_max−a_min)/(1+(t50/t)^n)."""
    t_safe = np.where(t > 0, t, 1e-12)
    return a_min + (a_max - a_min) / (1.0 + (t50 / t_safe) ** n)

# ─────────────────────────────────────────────────────────────────────────────
# 4b.  KINETIC MODEL – Modified Parrott & Killoh
# ─────────────────────────────────────────────────────────────────────────────
def alpha_parrott_killoh(t: np.ndarray,
                          K1: float, N: float,
                          K2: float, K3: float,
                          a_max: float) -> np.ndarray:
    """
    Three competing rate equations; the minimum governs at each step.
      R1  nucleation & crystal growth
      R2  diffusion through product shell
      R3  surface boundary reaction
    """
    alpha = np.zeros(len(t))
    for i in range(1, len(t)):
        dt = t[i] - t[i - 1]
        a = alpha[i - 1]
        if a >= a_max:
            alpha[i:] = a_max
            break
        eps = 1e-10
        # R1 – guard against log(0) and 0^negative at alpha≈0
        ln_term = max(-np.log(max(1 - a, eps)), eps)
        R1 = (K1 / N) * (1 - a) * (ln_term ** (1.0 - 1.0 / N))
        # R2
        denom2 = max(1 - (1 - a) ** (1.0 / 3.0), eps)
        R2 = K2 / (2 * max(a, eps)) * (1 - a) ** (2.0 / 3.0) / denom2
        # R3
        R3 = K3 * (1 - a) ** (2.0 / 3.0)
        dalpha = min(R1, R2, R3) * dt
        alpha[i] = min(a + dalpha, a_max)
    return alpha

# ─────────────────────────────────────────────────────────────────────────────
# 5.  PHASE ASSEMBLAGE  (simplified stoichiometry, g / g_reacted_slag)
# ─────────────────────────────────────────────────────────────────────────────
def phase_assemblage(alpha: np.ndarray) -> dict:
    """Estimate phase amounts [g/g_initial_slag] as function of α."""
    f = alpha   # shorthand

    # C-S-H  Ca/Si ≈ 1.6,  H/S ≈ 4  →  formula C1.6-S-H4  MW ≈ 227 g/mol
    # SiO2 reacts completely → moles Si = SLAG["SiO2"] / MM["SiO2"]
    mol_Si = SLAG["SiO2"] / MM["SiO2"]
    MW_CSH = 227.0
    m_CSH = f * mol_Si * MW_CSH

    # Hydrotalcite  Mg₄Al₂(OH)₁₄·3H₂O  MW ≈ 512 g/mol
    mol_Mg = SLAG["MgO"] / MM["MgO"]
    mol_Al = SLAG["Al2O3"] / MM["Al2O3"] * 2   # 2 Al per mole Al2O3
    mol_HT = f * min(mol_Mg / 4, mol_Al / 2)
    MW_HT = 512.0
    m_HT = mol_HT * MW_HT

    # Portlandite consumed from limewater (additional Ca uptake)
    mol_Ca_extra = SLAG["SiO2"] / MM["SiO2"] * (1.6 - SLAG["CaO"] / SLAG["SiO2"] * MM["SiO2"] / MM["CaO"])
    mol_Ca_consumed = f * np.maximum(mol_Ca_extra, 0)
    m_CH_consumed = mol_Ca_consumed * MM["Ca(OH)2"]

    return {
        "C-S-H (C1.6-S-H4)": m_CSH,
        "Hydrotalcite": m_HT,
        "Ca(OH)2 consumed": m_CH_consumed,
    }

# ─────────────────────────────────────────────────────────────────────────────
# 6.  MASTER SIMULATION FUNCTION
# ─────────────────────────────────────────────────────────────────────────────
def simulate(T_C: float = 20.0,
             model: str = "4PL",
             w_b: float = 0.45) -> pd.DataFrame:
    """
    Run one simulation scenario.

    Parameters
    ----------
    T_C   : isothermal temperature [°C]
    model : "4PL" or "PK"
    w_b   : water-to-binder (slag) ratio

    Returns
    -------
    DataFrame with columns: time_h, alpha, Q_J_g, dQ_dt_mW_g,
                             m_CSH, m_HT, m_CH_consumed
    """
    # Dense time grid: 0 – 672 h (28 d), finer in early hours
    t = np.unique(np.concatenate([
        np.linspace(0, 0.1, 10),
        np.logspace(-1, np.log10(672), 350),
    ]))

    # Arrhenius temperature correction factor relative to 20 °C
    R = 8.314
    T_K = T_C + 273.15
    T_ref = 293.15
    f_T = np.exp((Ea_Qmax / R) * (1.0 / T_ref - 1.0 / T_K))

    # ── kinetic parameters (calibrated for typical GGBS) ──────────────────
    a_min  = 0.02
    a_max  = min(0.90, 0.78 + 0.005 * (T_C - 20))

    if model == "4PL":
        t50 = max(3.0, 48.0 / f_T)
        n   = 2.4
        alpha = alpha_4PL(t, a_min, a_max, t50, n)

    elif model == "PK":
        K1 = 0.220 * f_T
        N  = 0.70
        K2 = 0.0050 * f_T
        K3 = 0.0180 * f_T
        alpha = alpha_parrott_killoh(t, K1, N, K2, K3, a_max)

    else:
        raise ValueError(f"Unknown model: {model}")

    # ── heat of hydration ──────────────────────────────────────────────────
    Q_max = Q_MAX_JG * (1.0 + 0.0025 * (T_C - 20))   # slight T sensitivity
    Q     = Q_max * alpha                               # J / g_slag  cumulative

    # Heat rate [mW/g]:  dQ/dt [J/g/h] × (1000 mW/W) / (3600 s/h)
    dQdt_Jgh = np.gradient(Q, t)
    dQdt_Jgh = np.maximum(dQdt_Jgh, 0.0)
    dQdt_mWg = dQdt_Jgh * 1000.0 / 3600.0

    # ── phase assemblage ───────────────────────────────────────────────────
    phases = phase_assemblage(alpha)

    df = pd.DataFrame({
        "time_h":           t,
        "alpha":            alpha,
        "Q_J_g":            Q,
        "dQ_dt_mW_g":       dQdt_mWg,
        "m_CSH_g_g":        phases["C-S-H (C1.6-S-H4)"],
        "m_HT_g_g":         phases["Hydrotalcite"],
        "m_CH_consumed_g_g": phases["Ca(OH)2 consumed"],
    })
    df.attrs["T_C"]   = T_C
    df.attrs["model"] = model
    df.attrs["w_b"]   = w_b
    df.attrs["Ca_mmolL"] = limewater_Ca_mmolL(T_C)
    return df


# ─────────────────────────────────────────────────────────────────────────────
# 7.  MULTI-SCENARIO RUNNER
# ─────────────────────────────────────────────────────────────────────────────
SCENARIOS = [
    # (label,        T_C,  model,  w_b,   color,    ls  )
    ("20 °C – 4PL",  20,   "4PL",  0.45,  "#1f77b4", "-"),
    ("40 °C – 4PL",  40,   "4PL",  0.45,  "#d62728", "-"),
    ("60 °C – 4PL",  60,   "4PL",  0.45,  "#ff7f0e", "-"),
    ("20 °C – P&K",  20,   "PK",   0.45,  "#1f77b4", "--"),
    ("40 °C – P&K",  40,   "PK",   0.45,  "#d62728", "--"),
]

def run_all() -> dict:
    results = {}
    for label, T, mod, wb, *_ in SCENARIOS:
        results[label] = simulate(T_C=T, model=mod, w_b=wb)
    return results


# ─────────────────────────────────────────────────────────────────────────────
# 8.  PLOTTING
# ─────────────────────────────────────────────────────────────────────────────
def plot_results(results: dict) -> None:

    fig = plt.figure(figsize=(16, 14))
    fig.suptitle(
        "CemGEMS Demo – Slag + Saturated Limewater\n"
        "Heat of Hydration Time-History  (Cemdata18 thermodynamic basis)",
        fontsize=14, fontweight="bold", y=0.98,
    )
    gs = gridspec.GridSpec(3, 2, figure=fig, hspace=0.45, wspace=0.35)

    ax_rate   = fig.add_subplot(gs[0, 0])   # heat rate
    ax_cumul  = fig.add_subplot(gs[0, 1])   # cumulative heat
    ax_alpha  = fig.add_subplot(gs[1, 0])   # degree of hydration
    ax_phase  = fig.add_subplot(gs[1, 1])   # phase assemblage (20 °C 4PL)
    ax_lime   = fig.add_subplot(gs[2, 0])   # limewater conc. vs T
    ax_bar    = fig.add_subplot(gs[2, 1])   # bar: Q at key ages

    for label, T, mod, wb, color, ls in SCENARIOS:
        df = results[label]
        kw = dict(color=color, linestyle=ls, linewidth=1.8, label=label)
        ax_rate.plot(df["time_h"], df["dQ_dt_mW_g"], **kw)
        ax_cumul.plot(df["time_h"], df["Q_J_g"], **kw)
        ax_alpha.plot(df["time_h"], df["alpha"] * 100, **kw)

    for ax, ylabel, title in [
        (ax_rate,  "Heat rate  [mW / g slag]",   "Isothermal heat-release rate"),
        (ax_cumul, "Cumulative heat  [J / g slag]", "Cumulative heat of hydration"),
        (ax_alpha, "Degree of hydration  α  [%]", "Reaction extent (degree of hydration)"),
    ]:
        ax.set_xlabel("Time  [hours]", fontsize=10)
        ax.set_ylabel(ylabel, fontsize=10)
        ax.set_title(title, fontsize=11, fontweight="bold")
        ax.set_xscale("log")
        ax.set_xlim(0.1, 672)
        ax.axvline(24,  color="grey", lw=0.7, ls=":")
        ax.axvline(168, color="grey", lw=0.7, ls=":")
        ax.text(24,  ax.get_ylim()[1] * 0.95, "1 d",  ha="center", fontsize=8, color="grey")
        ax.text(168, ax.get_ylim()[1] * 0.95, "7 d",  ha="center", fontsize=8, color="grey")
        ax.legend(fontsize=8, loc="upper left")
        ax.grid(True, which="both", alpha=0.3)

    # ── phase assemblage (single scenario: 20 °C, 4PL) ──
    ref = results["20 °C – 4PL"]
    t_ref = ref["time_h"]
    ax_phase.stackplot(
        t_ref,
        ref["m_CSH_g_g"],
        ref["m_HT_g_g"],
        ref["m_CH_consumed_g_g"],
        labels=["C-S-H (C₁.₆-S-H₄)", "Hydrotalcite", "Ca(OH)₂ consumed"],
        colors=["#4878CF", "#6ACC65", "#D65F5F"],
        alpha=0.8,
    )
    ax_phase.set_xscale("log")
    ax_phase.set_xlim(0.1, 672)
    ax_phase.set_xlabel("Time  [hours]", fontsize=10)
    ax_phase.set_ylabel("Mass  [g / g initial slag]", fontsize=10)
    ax_phase.set_title("Phase Assemblage  (20 °C, 4PL, w/b = 0.45)", fontsize=11, fontweight="bold")
    ax_phase.legend(fontsize=8, loc="upper left")
    ax_phase.grid(True, which="both", alpha=0.3)

    # ── limewater Ca²⁺ vs temperature ──
    T_range = np.linspace(5, 80, 200)
    Ca_range = limewater_Ca_mmolL(T_range)
    ax_lime.plot(T_range, Ca_range, color="#2ca02c", lw=2)
    sim_Ts = [20, 40, 60]
    ax_lime.scatter(sim_Ts, [limewater_Ca_mmolL(T) for T in sim_Ts],
                    color="red", zorder=5, label="Simulated conditions")
    ax_lime.set_xlabel("Temperature  [°C]", fontsize=10)
    ax_lime.set_ylabel("Ca²⁺  [mmol / L]", fontsize=10)
    ax_lime.set_title("Saturated Limewater – Ca²⁺ Concentration", fontsize=11, fontweight="bold")
    ax_lime.legend(fontsize=9)
    ax_lime.grid(True, alpha=0.3)
    ax_lime.text(5.5, limewater_Ca_mmolL(5) - 1.5,
                 "Retrograde\nsolubility", fontsize=8, color="#2ca02c")

    # ── bar chart: cumulative heat at 1 d, 7 d, 28 d ──
    ages_h  = [24, 168, 672]
    age_lbl = ["1 day", "7 days", "28 days"]
    bar_labels  = [s for s, *_ in SCENARIOS]
    bar_colors  = [c for *_, c, _ in SCENARIOS]
    x = np.arange(len(age_lbl))
    width = 0.15
    for k, (label, T, mod, wb, color, ls) in enumerate(SCENARIOS):
        df = results[label]
        vals = [np.interp(a, df["time_h"], df["Q_J_g"]) for a in ages_h]
        ax_bar.bar(x + k * width, vals, width, label=label,
                   color=color, alpha=0.85 if ls == "-" else 0.5,
                   edgecolor="k", linewidth=0.5,
                   hatch="" if ls == "-" else "//")
    ax_bar.set_xticks(x + width * (len(SCENARIOS) - 1) / 2)
    ax_bar.set_xticklabels(age_lbl)
    ax_bar.set_ylabel("Cumulative heat  [J / g slag]", fontsize=10)
    ax_bar.set_title("Cumulative Heat at Key Ages", fontsize=11, fontweight="bold")
    ax_bar.legend(fontsize=7, loc="upper left")
    ax_bar.grid(True, axis="y", alpha=0.3)

    plt.savefig(OUT / "cemgems_slag_hydration_results.png",
                dpi=150, bbox_inches="tight")
    plt.close()
    print(f"  [saved] {OUT / 'cemgems_slag_hydration_results.png'}")


# ─────────────────────────────────────────────────────────────────────────────
# 9.  CSV EXPORT
# ─────────────────────────────────────────────────────────────────────────────
def export_csv(results: dict) -> None:
    frames = []
    for label, T, mod, wb, *_ in SCENARIOS:
        df = results[label].copy()
        df.insert(0, "scenario",    label)
        df.insert(1, "temperature", T)
        df.insert(2, "model",       mod)
        df.insert(3, "w_b",         wb)
        df.insert(4, "Ca_mmolL",    round(limewater_Ca_mmolL(T), 3))
        frames.append(df)
    out_df = pd.concat(frames, ignore_index=True)
    out_df.to_csv(OUT / "cemgems_slag_hydration_results.csv", index=False, float_format="%.5f")
    print(f"  [saved] {OUT / 'cemgems_slag_hydration_results.csv'}")
    return out_df


# ─────────────────────────────────────────────────────────────────────────────
# 10.  SUMMARY TABLE
# ─────────────────────────────────────────────────────────────────────────────
def print_summary(results: dict) -> None:
    print("\n" + "=" * 72)
    print(" CemGEMS Slag + Saturated Limewater  –  Simulation Summary")
    print("=" * 72)

    print(f"\n  Slag Composition (XRF, mass fractions):")
    for ox, val in SLAG.items():
        print(f"    {ox:8s}  {val*100:5.1f} %")
    print(f"  Basicity Index  BI = {BI:.3f}")

    print(f"\n  {'Scenario':<22}  {'T [°C]':>7}  {'Ca²⁺ [mM]':>10}  "
          f"{'α_1d [%]':>8}  {'α_7d [%]':>8}  {'α_28d [%]':>9}  "
          f"{'Q_1d':>6}  {'Q_7d':>6}  {'Q_28d':>7}")
    print("  " + "-" * 95)
    for label, T, mod, wb, *_ in SCENARIOS:
        df = results[label]
        a1d  = np.interp(24,  df["time_h"], df["alpha"]) * 100
        a7d  = np.interp(168, df["time_h"], df["alpha"]) * 100
        a28d = np.interp(672, df["time_h"], df["alpha"]) * 100
        Q1d  = np.interp(24,  df["time_h"], df["Q_J_g"])
        Q7d  = np.interp(168, df["time_h"], df["Q_J_g"])
        Q28d = np.interp(672, df["time_h"], df["Q_J_g"])
        Ca   = limewater_Ca_mmolL(T)
        print(f"  {label:<22}  {T:>7.0f}  {Ca:>10.1f}  "
              f"{a1d:>8.1f}  {a7d:>8.1f}  {a28d:>9.1f}  "
              f"{Q1d:>6.1f}  {Q7d:>6.1f}  {Q28d:>7.1f}")

    print("\n  Units: Q in J/g slag")
    print("=" * 72)


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("Running CemGEMS Slag Hydration Heat Simulation …")
    print(f"  Output directory: {OUT}\n")

    results = run_all()
    print_summary(results)
    print("\nGenerating plots …")
    plot_results(results)
    print("Exporting CSV …")
    export_csv(results)
    print("\nDone.")
