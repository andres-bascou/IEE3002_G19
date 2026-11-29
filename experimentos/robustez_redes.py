"""
experimentos/robustez_redes.py
==============================
Robustez de los resultados de HC frente a la red: se resuelven TODAS las redes de data/grid_tests/
(redes radiales aleatorias generadas con preprocesamiento/generacion_redes_aleatorias.py) con el
problema de optimización EXACTO del proyecto (MIQCP: cono P² + Q² = v·l como igualdad, objetivo
max ΣP^PV, sin vertimiento, T = 24 h, julio) y 6 escenarios de BESS por red:

    sin_bess | 2 x 50 kW | 2 x 250 kW | 2 x 500 kW | 2 x 1 MW | 2 x 2 MW

Con BESS: 2 unidades de P MW, autonomía de 2 h (E = 2·P MWh), η_ch = η_dis = 95 %, SoC 10-90 %,
SoC final según (19) del informe. Los BESS solo pueden conectarse en 8 barras candidatas sorteadas
al azar en cada red (sin la barra slack); el modelo elige 2 de esas 8. El sorteo es reproducible
(depende de --semilla-bess y del nombre de la red) y es el MISMO en los 6 escenarios de una red, para
que los incrementos de HC sean comparables. Las candidatas quedan en el JSON (bess_candidatas). El PV
puede ir en cualquier barra, siempre con factor de potencia unitario (Q_pv = 0, constante PV_FP). El límite de exportación de 4.6 MW de [4] queda activo (default del proyecto;
--sin-limite-exportacion lo quita).

Salidas:
    results/robustez_redes/<red>.json                  un JSON por red (6 escenarios; reanudable)
    results/robustez_redes/robustez_redes_consolidado.json   tabla plana + estadísticos
    results/figures/robustez_redes/*.png / *.pdf       figuras de los 4 indicadores

Indicadores y estadísticos (sobre las redes):
    Hosting Capacity [kW]      media, mediana y desviación estándar (muestral, ddof = 1)
    Incremento del HC [%]      media, mediana y percentiles 10-90, respecto del HC sin BESS de la misma red
    Tiempo de resolución [s]   mediana y percentil 90
    Instancias resueltas [%]   con óptimo probado (gap <= mip_gap dentro del límite de tiempo) y,
                               aparte, con alguna solución factible

Detalles del método:
    * Una "instancia" es un par (red, escenario). Si Gurobi llega al límite de tiempo, el HC es el de la
      mejor solución encontrada (cota inferior) y la instancia cuenta como NO resuelta (sí cuenta como
      "con solución"). Sus cotas superiores quedan en el JSON (HC_cota_kW).
    * Las redes de grid_tests no son la IEEE 33-bus, así que no se usa el flujo AC de pandapower
      (está fijo a case33bw). La exactitud del cono se verifica con la brecha relativa
      (v·l − P² − Q²)/(v·l) (campo conic_exact) y no hay pérdidas ficticias.
    * Los BESS cargan solo en las horas con sol (α_t > 0) y descargan solo en las demás
      (bess_horas_carga). Esto reemplaza las binarias μ de carga/descarga (restr. 22-23 del informe)
      y excluye cargar y descargar a la vez (decisión de la entrega final, README D8/D10).
      --bess-binarias vuelve a las binarias μ (más lento).
    * Reanudable: cada escenario resuelto se guarda al terminar y no se repite (--rehacer lo fuerza).

Uso (desde cualquier carpeta):
    python experimentos/robustez_redes.py                       # resuelve todo y hace las figuras
    python experimentos/robustez_redes.py --time-limit 600 --workers 4
    python experimentos/robustez_redes.py --redes 1 2 3 --escenarios sin_bess bess_500kW
    python experimentos/robustez_redes.py --solo-figuras        # rehace estadísticos y figuras (sin Gurobi)
    HC_WORKERS=1 python experimentos/robustez_redes.py
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import sys
import time
import traceback
import zlib
from pathlib import Path

import numpy as np
import pandas as pd

# OJO: NO usar rutas absolutas (p.ej. r"C:\Users\..." o "/Users/..."): solo funcionan en un PC.
# Se resuelve la raíz del proyecto relativa a este archivo (<raíz>/<carpeta>/este_script.py).
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # raíz del proyecto
sys.path.insert(0, BASE_DIR)

GRID_TESTS_DIR = Path(BASE_DIR) / "data" / "grid_tests"
RESULTS_DIR = Path(BASE_DIR) / "results" / "robustez_redes"
FIGURES_DIR = Path(BASE_DIR) / "results" / "figures" / "robustez_redes"
CONSOLIDADO = RESULTS_DIR / "robustez_redes_consolidado.json"

# --- Escenarios: nombre -> potencia por unidad de BESS [MW] (0 = sin BESS) ---------------------------
ESCENARIOS = {
    "sin_bess": 0.0,
    "bess_50kW": 0.050,
    "bess_250kW": 0.250,
    "bess_500kW": 0.500,
    "bess_1MW": 1.0,
    "bess_2MW": 2.0,
}
ETIQUETAS = {
    "sin_bess": "Sin BESS",
    "bess_50kW": "2×50 kW",
    "bess_250kW": "2×250 kW",
    "bess_500kW": "2×500 kW",
    "bess_1MW": "2×1 MW",
    "bess_2MW": "2×2 MW",
}
N_BESS = 2
N_CANDIDATAS_BESS = 8       # barras candidatas a BESS por red (sorteadas, sin la slack)
SEMILLA_BESS = 0
TAU_H = 2.0                 # autonomía [h]: E = tau · P
ETA = 0.95                  # η_ch = η_dis
MES = 7                     # día de diseño: julio (como el resto de la entrega final)
P_S_REF_PU = -0.46          # exportación <= 4.6 MW (default del proyecto)
PV_FP = 1.0                 # factor de potencia de las plantas PV: siempre unitario (Q_pv = 0)
P_PV_MAX_MW = 20.0          # tope por barra: no queda activo (ver config_tabla1)
STATUS_OPTIMO = 2           # GRB.OPTIMAL
STATUS_TIEMPO = 9           # GRB.TIME_LIMIT

WORKERS = int(os.environ.get("HC_WORKERS", "2"))


# =============================================================================
# 1. REDES
# =============================================================================
def listar_redes() -> list:
    """Carpetas red_s*_* de data/grid_tests, ordenadas."""
    return sorted(p.name for p in GRID_TESTS_DIR.iterdir()
                  if p.is_dir() and (p / "nodes.csv").exists() and (p / "branches.csv").exists())


def seleccionar_redes(todas: list, pedidas) -> list:
    """--redes acepta nombres completos o solo el número (1 -> red_s42_001)."""
    if not pedidas:
        return todas
    out = []
    for r in pedidas:
        if r in todas:
            out.append(r)
            continue
        if str(r).isdigit():
            hit = [n for n in todas if n.endswith(f"_{int(r):03d}")]
            if hit:
                out.extend(hit)
                continue
        raise SystemExit(f"Red '{r}' no encontrada en {GRID_TESTS_DIR}.")
    return list(dict.fromkeys(out))


def leer_red(nombre: str):
    d = GRID_TESTS_DIR / nombre
    nodes = pd.read_csv(d / "nodes.csv")
    branches = pd.read_csv(d / "branches.csv")
    nodes.columns = [c.strip() for c in nodes.columns]
    branches.columns = [c.strip() for c in branches.columns]
    meta = {}
    if (d / "meta.json").exists():
        with open(d / "meta.json", encoding="utf-8") as f:
            meta = json.load(f)
    return nodes, branches, meta


# =============================================================================
# 2. RESOLUCIÓN (Gurobi se importa aquí: --solo-figuras no lo necesita)
# =============================================================================
def candidatas_bess(nombre_red: str, nodes: pd.DataFrame, n: int, semilla: int) -> list:
    """n barras de carga (todas menos la slack) sorteadas al azar, de forma reproducible: dependen
    solo de (semilla, nombre de la red), así que son las mismas en todos los escenarios de la red."""
    cargas = sorted(int(b) for b, t in zip(nodes["bus_id"], nodes["tipo"])
                    if str(t).strip().lower() != "slack")
    rng = np.random.default_rng([int(semilla), zlib.crc32(nombre_red.encode("utf-8"))])
    return sorted(int(b) for b in rng.choice(cargas, size=min(n, len(cargas)), replace=False))


def configuracion(P_mw: float, n_barras: int, ajustes: dict, bess_cand=None):
    """HCConfig del escenario: modelo exacto de 24 h; PV en cualquier barra y BESS en bess_cand."""
    from modelo.misocp_hc_bess import HCConfig, resolve_data_dir
    from modelo.misocp_hc_bess import load_pv_profile
    base = dict(
        data_dir=None, T=24, month=ajustes["mes"], exact_cone=True, objective="pv",
        curtailment_allowed=False, pv_pf=PV_FP, p_pv_max_mw=P_PV_MAX_MW, n_pv_max=n_barras - 1,
        pv_candidates=None, p_s_ref_pu=ajustes["p_s_ref_pu"],
        mip_gap=ajustes["mip_gap"], time_limit=ajustes["time_limit"], output_flag=0,
        eta_ch=ETA, eta_dis=ETA, threads=ajustes["threads"])
    if P_mw > 0:
        base.update(n_bess_max=N_BESS, bess_candidates=list(bess_cand), p_b_max_mw=P_mw,
                    e_b_max_mwh=TAU_H * P_mw, tau_min=TAU_H, tau_max=TAU_H,
                    bess_mu_binaries=True)
        if ajustes["bess_ventanas"]:
            alpha = load_pv_profile(resolve_data_dir(), 24, ajustes["mes"])
            base.update(bess_mu_binaries=False,
                        bess_horas_carga=[int(t) for t in alpha.index if alpha[t] > 0])
    else:
        base.update(n_bess_max=0, bess_candidates=[])
    return HCConfig(**base)


def resolver_instancia(nombre_red: str, escenario: str, ajustes: dict) -> dict:
    """Resuelve (red, escenario) con el modelo exacto y devuelve un resumen compacto (JSON)."""
    from modelo.misocp_hc_bess import (build_model, build_network, extract_results,
                                       load_demand_profiles, load_pv_profile, resolve_data_dir)
    nodes, branches, _ = leer_red(nombre_red)
    cand = candidatas_bess(nombre_red, nodes, ajustes["n_candidatas_bess"], ajustes["semilla_bess"])
    cfg = configuracion(ESCENARIOS[escenario], len(nodes), ajustes, cand)
    data_dir = resolve_data_dir(cfg.data_dir)
    demanda = load_demand_profiles(data_dir, cfg.demand_basis, cfg.T)
    alpha = load_pv_profile(data_dir, cfg.T, cfg.month, cfg.alpha_file)
    net = build_network(nodes, branches, demanda, cfg)

    t0 = time.time()
    m, X = build_model(net, alpha, cfg)
    m.optimize()
    pared_s = time.time() - t0
    S = cfg.s_base_mva
    energia_h = float(alpha.sum()) * cfg.dt          # E_PV = HC · Σα_t  =>  HC = objetivo / Σα_t
    out = {"red": nombre_red, "escenario": escenario, "P_bess_MW": ESCENARIOS[escenario],
           "n_barras": len(nodes), "bess_candidatas": cand if ESCENARIOS[escenario] > 0 else [],
           "status": int(m.Status), "tiempo_s": float(m.Runtime),
           "tiempo_total_s": float(pared_s), "n_binarias": int(m.NumBinVars)}
    try:
        out["HC_cota_kW"] = float(m.ObjBound) * S * 1000.0 / energia_h if m.IsMIP else None
    except Exception:                                                    # noqa: BLE001
        out["HC_cota_kW"] = None
    r = extract_results(m, X, net, cfg)
    s = r["summary"]
    out["con_solucion"] = bool(s.get("solution"))
    if not out["con_solucion"]:
        out.update(HC_kW=None, optima=False, mip_gap=None)
        return out
    gap = float(m.MIPGap) if m.IsMIP else 0.0
    out.update(
        HC_kW=float(s["hosting_capacity_PV_MW"]) * 1000.0, mip_gap=gap,
        optima=bool(m.Status == STATUS_OPTIMO and gap <= cfg.mip_gap + 1e-12),
        sitios_pv_kW={int(b): float(p) * 1000.0 for b, p in zip(r["pv_sites"]["bus"], r["pv_sites"]["P_cap_MW"])
                      if p * 1000.0 >= 1.0},
        bess=[{"bus": int(b), "P_MW": float(p), "E_MWh": float(e)}
              for b, p, e in zip(r["bess_sites"]["bus"], r["bess_sites"]["P_cap_MW"],
                                 r["bess_sites"]["E_cap_MWh"])] if len(r["bess_sites"]) else [],
        BESS_P_MW=float(s["BESS_P_MW"]), BESS_E_MWh=float(s["BESS_E_MWh"]),
        perdidas_MWh=float(s["losses_MWh"]), brecha_cono_rel=float(s["conic_gap_rel"]),
        conic_exact=bool(s["conic_exact"]), bess_simultaneo_MW=float(s["bess_simultaneo_MW"]),
        Vmax_pu=float(r["voltages"].to_numpy().max()), Vmin_pu=float(r["voltages"].to_numpy().min()),
        Imax_A=float(r["branch_flows"]["I_A"].max()) if len(r["branch_flows"]) else None,
        export_max_kW=float(-r["substation"]["P_S_MW"].min() * 1000.0))
    return out


def _worker(args):
    """Proceso hijo (spawn): una instancia. Los errores se devuelven y NO se guardan (se reintentan)."""
    nombre, esc, ajustes = args
    try:
        return nombre, esc, resolver_instancia(nombre, esc, ajustes), None
    except Exception:                                                    # noqa: BLE001
        return nombre, esc, None, traceback.format_exc()


# =============================================================================
# 3. PERSISTENCIA (un JSON por red)
# =============================================================================
def ruta_red(nombre: str) -> Path:
    return RESULTS_DIR / f"{nombre}.json"


def cargar_red_json(nombre: str, ajustes: dict, rehacer: bool) -> dict:
    p = ruta_red(nombre)
    if p.exists() and not rehacer:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        previos = d.get("ajustes", {})
        distintos = {k: (previos.get(k), ajustes[k]) for k in AJUSTES_QUE_CAMBIAN_EL_RESULTADO
                     if previos.get(k) != ajustes[k]}
        if distintos:
            raise SystemExit(f"{p.name} se resolvió con otros ajustes {distintos} (guardado, pedido). "
                             "Usa --rehacer para volver a resolver, o los mismos ajustes.")
        return d
    _, _, meta = leer_red(nombre)
    return {"red": nombre, "meta": meta, "ajustes": ajustes, "escenarios": {}}


def guardar_red_json(d: dict):
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    p = ruta_red(d["red"])
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False, default=float)
    os.replace(tmp, p)


AJUSTES_QUE_CAMBIAN_EL_RESULTADO = ("mes", "p_s_ref_pu", "mip_gap", "bess_ventanas",
                                    "n_candidatas_bess", "semilla_bess")
# AJUSTES_QUE_CAMBIAN_EL_RESULTADO = ("mes", "p_s_ref_pu", "mip_gap", "time_limit", "bess_ventanas",
#                                    "n_candidatas_bess", "semilla_bess")


def resolver_todo(redes: list, escenarios: list, ajustes: dict, workers: int, rehacer: bool) -> list:
    jsons = {n: cargar_red_json(n, ajustes, rehacer) for n in redes}
    pendientes = [(n, e, ajustes) for n in redes for e in escenarios
                  if rehacer or e not in jsons[n]["escenarios"]]
    total = len(redes) * len(escenarios)
    print(f"{len(redes)} redes x {len(escenarios)} escenarios = {total} instancias; "
          f"{total - len(pendientes)} ya resueltas, {len(pendientes)} por resolver "
          f"({workers} en paralelo, {ajustes['threads']} hilos c/u, límite {ajustes['time_limit']:.0f} s).",
          flush=True)
    errores, hechas, t0 = [], 0, time.time()
    if pendientes:
        ctx = mp.get_context("spawn")
        with ctx.Pool(workers) as pool:
            for nombre, esc, res, err in pool.imap_unordered(_worker, pendientes):
                hechas += 1
                if err:
                    errores.append((nombre, esc))
                    print(f"[{hechas}/{len(pendientes)}] {nombre} | {esc}: ERROR\n{err}", flush=True)
                    continue
                jsons[nombre]["escenarios"][esc] = res
                guardar_red_json(jsons[nombre])
                hc = f"{res['HC_kW']:9.1f} kW" if res.get("HC_kW") is not None else "  sin solución"
                print(f"[{hechas}/{len(pendientes)}] {nombre} | {esc:<11} HC = {hc} | "
                      f"{'óptimo' if res.get('optima') else 'NO óptimo'} (status {res['status']}) | "
                      f"{res['tiempo_s']:.0f} s | transcurrido {(time.time() - t0) / 60:.1f} min", flush=True)
    return errores


# =============================================================================
# 4. TABLA PLANA Y ESTADÍSTICOS
# =============================================================================
def cargar_tabla(redes: list = None) -> pd.DataFrame:
    """Lee results/robustez_redes/red_*.json y arma una fila por instancia (red, escenario)."""
    filas = []
    for p in sorted(RESULTS_DIR.glob("red_*.json")):
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if redes and d["red"] not in redes:
            continue
        for esc, r in d["escenarios"].items():
            filas.append({"red": d["red"], "escenario": esc, "n_barras": d["meta"].get("n_barras", r.get("n_barras")),
                          "con_solucion": bool(r.get("con_solucion")), "optima": bool(r.get("optima")),
                          "status": r.get("status"), "HC_kW": r.get("HC_kW"), "HC_cota_kW": r.get("HC_cota_kW"),
                          "mip_gap": r.get("mip_gap"), "tiempo_s": r.get("tiempo_s")})
    df = pd.DataFrame(filas)
    if df.empty:
        return df
    base = df[df["escenario"] == "sin_bess"].set_index("red")
    base_ok = base["HC_kW"].where(base["con_solucion"])
    df["HC_base_kW"] = df["red"].map(base_ok)
    ok = df["con_solucion"] & df["HC_base_kW"].notna() & (df["HC_base_kW"] > 1e-6) & (df["escenario"] != "sin_bess")
    df["incremento_pct"] = np.where(ok, 100.0 * (df["HC_kW"] / df["HC_base_kW"] - 1.0), np.nan)
    # Misma métrica pero solo con ambas instancias (base y escenario) resueltas al óptimo
    base_opt = base["optima"].astype(bool)
    df["base_optima"] = df["red"].map(base_opt).fillna(False).astype(bool)
    df["incremento_pct_optimas"] = np.where(ok & df["optima"] & df["base_optima"], df["incremento_pct"], np.nan)
    return df


def _estad(x: pd.Series, claves: dict) -> dict:
    x = x.dropna().astype(float)
    out = {"n": int(len(x))}
    if len(x) == 0:
        return {**out, **{k: None for k in claves}}
    f = {"media": lambda a: float(np.mean(a)), "mediana": lambda a: float(np.median(a)),
         "desv_std": lambda a: float(np.std(a, ddof=1)) if len(a) > 1 else 0.0,
         "p10": lambda a: float(np.percentile(a, 10)), "p90": lambda a: float(np.percentile(a, 90))}
    return {**out, **{k: f[k](x) for k in claves}}


def estadisticos(df: pd.DataFrame) -> dict:
    """Estadísticos recomendados por indicador y escenario."""
    out = {}
    for esc in ESCENARIOS:
        d = df[df["escenario"] == esc]
        if d.empty:
            continue
        con_sol = d[d["con_solucion"]]
        out[esc] = {
            "n_instancias": int(len(d)),
            "HC_kW": _estad(con_sol["HC_kW"], ("media", "mediana", "desv_std")),
            "incremento_HC_pct": (None if esc == "sin_bess" else
                                  _estad(d["incremento_pct"], ("media", "mediana", "p10", "p90"))),
            "incremento_HC_pct_solo_optimas": (None if esc == "sin_bess" else
                                               _estad(d["incremento_pct_optimas"], ("media", "mediana", "p10", "p90"))),
            "tiempo_s": _estad(d["tiempo_s"], ("mediana", "p90")),
            "instancias_resueltas_pct": 100.0 * float(d["optima"].mean()),
            "instancias_con_solucion_pct": 100.0 * float(d["con_solucion"].mean()),
        }
    return out


def guardar_consolidado(df: pd.DataFrame, est: dict, ajustes_ultimos: dict = None):
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "descripcion": "Robustez de HC y BESS en las redes de data/grid_tests (julio, 24 h, MIQCP exacto)",
        "escenarios": {k: {"P_por_BESS_MW": v, "n_BESS": 0 if v == 0 else N_BESS,
                           "autonomia_h": None if v == 0 else TAU_H, "eta": None if v == 0 else ETA}
                       for k, v in ESCENARIOS.items()},
        "n_redes": int(df["red"].nunique()) if len(df) else 0,
        "ajustes": ajustes_ultimos,
        "definiciones": {
            "instancia_resuelta": "status OPTIMAL con gap <= mip_gap dentro del límite de tiempo",
            "incremento_HC_pct": "100·(HC_escenario/HC_sin_BESS − 1) de la misma red; solo si ambas tienen solución",
            "tiempo_s": "Runtime de Gurobi; si llegó al límite de tiempo vale ≈ el límite (dato censurado)",
            "desv_std": "muestral (ddof = 1)"},
        "estadisticos": est,
        "instancias": json.loads(df.to_json(orient="records")) if len(df) else [],
    }
    with open(CONSOLIDADO, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


# =============================================================================
# 5. FIGURAS
# =============================================================================
def figuras(df: pd.DataFrame, est: dict) -> list:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    FIGURES_DIR.mkdir(parents=True, exist_ok=True)
    escs = [e for e in ESCENARIOS if e in est]
    bess = [e for e in escs if e != "sin_bess"]
    lab = [ETIQUETAS[e] for e in escs]
    n_redes = df["red"].nunique()
    C = {"media": "#1f4e79", "mediana": "#e07b00", "std": "#555555", "p90": "#b22222", "pts": "#9aa5b1",
         "ok": "#2e7d32", "sol": "#90a4ae"}
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False,
                         "axes.grid": True, "grid.alpha": 0.25, "axes.axisbelow": True})
    rng = np.random.default_rng(0)
    guardadas = []

    def guardar(fig, nombre):
        for ext in ("png", "pdf"):
            p = FIGURES_DIR / f"{nombre}.{ext}"
            fig.savefig(p, dpi=200, bbox_inches="tight")
            guardadas.append(p)
        plt.close(fig)

    def dibujar_hc(ax):
        x = np.arange(len(escs))
        for i, e in enumerate(escs):
            y = df[(df["escenario"] == e) & df["con_solucion"]]["HC_kW"].dropna() / 1000.0
            ax.scatter(i + rng.uniform(-0.28, 0.28, len(y)), y, s=9, color=C["pts"], alpha=0.55, zorder=1)
        med = [est[e]["HC_kW"]["mediana"] / 1000.0 for e in escs]
        mu = [est[e]["HC_kW"]["media"] / 1000.0 for e in escs]
        sd = [est[e]["HC_kW"]["desv_std"] / 1000.0 for e in escs]
        ax.errorbar(x - 0.12, mu, yerr=sd, fmt="o", color=C["media"], capsize=4, lw=1.6, ms=7,
                    label="Media ± desv. estándar", zorder=3)
        ax.scatter(x + 0.12, med, marker="D", color=C["mediana"], s=36, label="Mediana", zorder=4)
        ax.set_xticks(x, lab)
        ax.set_ylabel("Hosting capacity [MW]")
        ax.set_title(f"Hosting capacity por escenario (puntos: cada red, n = {n_redes})")
        ax.legend(frameon=False, loc="upper left")

    def dibujar_incremento(ax):
        x = np.arange(len(bess))
        for i, e in enumerate(bess):
            y = df[df["escenario"] == e]["incremento_pct"].dropna()
            ax.scatter(i + rng.uniform(-0.28, 0.28, len(y)), y, s=9, color=C["pts"], alpha=0.55, zorder=1)
        s = [est[e]["incremento_HC_pct"] for e in bess]
        med = np.array([v["mediana"] for v in s], float)
        lo = np.array([v["p10"] for v in s], float)
        hi = np.array([v["p90"] for v in s], float)
        ax.errorbar(x, med, yerr=[med - lo, hi - med], fmt="none", ecolor=C["mediana"], capsize=6, lw=2.2,
                    label="Percentiles 10–90", zorder=3)
        ax.scatter(x, [v["media"] for v in s], marker="o", color=C["media"], s=46, label="Media", zorder=4)
        ax.scatter(x, med, marker="D", color=C["mediana"], s=36, label="Mediana", zorder=5)
        ax.axhline(0, color="k", lw=0.8)
        ax.set_xticks(x, [ETIQUETAS[e] for e in bess])
        ax.set_ylabel("Incremento del HC vs. sin BESS [%]")
        ax.set_title("Incremento del HC respecto del caso sin BESS (misma red)")
        ax.legend(frameon=False, loc="upper left")

    def dibujar_tiempo(ax):
        x = np.arange(len(escs))
        med = np.array([est[e]["tiempo_s"]["mediana"] for e in escs], float)
        p90 = np.array([est[e]["tiempo_s"]["p90"] for e in escs], float)
        w = 0.38
        ax.bar(x - w / 2, med, w, color=C["mediana"], label="Mediana")
        ax.bar(x + w / 2, p90, w, color=C["p90"], label="Percentil 90")
        for xi, v in zip(x - w / 2, med):
            ax.text(xi, v * 1.08, f"{v:.1f}", ha="center", va="bottom", fontsize=8)
        for xi, v in zip(x + w / 2, p90):
            ax.text(xi, v * 1.08, f"{v:.1f}", ha="center", va="bottom", fontsize=8)
        ax.set_yscale("log")
        ax.set_ylim(top=max(p90.max(), med.max()) * 3.0)
        ax.set_xticks(x, lab)
        ax.set_ylabel("Tiempo de resolución [s] (escala log)")
        ax.set_title("Tiempo de resolución por instancia")
        ax.legend(frameon=False, loc="upper left")

    def dibujar_resueltas(ax):
        x = np.arange(len(escs))
        w = 0.38
        sol = [est[e]["instancias_con_solucion_pct"] for e in escs]
        opt = [est[e]["instancias_resueltas_pct"] for e in escs]
        ax.bar(x - w / 2, opt, w, color=C["ok"], label="Óptimo probado (resuelta)")
        ax.bar(x + w / 2, sol, w, color=C["sol"], label="Con solución factible")
        for xi, v in zip(x - w / 2, opt):
            ax.text(xi, v + 1, f"{v:.0f}%", ha="center", va="bottom", fontsize=8)
        for xi, v in zip(x + w / 2, sol):
            ax.text(xi, v + 1, f"{v:.0f}%", ha="center", va="bottom", fontsize=8)
        ax.set_ylim(0, 125)
        ax.set_xticks(x, lab)
        ax.set_ylabel("Instancias [%]")
        ax.set_title(f"Instancias resueltas (de {n_redes} redes por escenario)")
        ax.legend(frameon=False, loc="upper center", ncol=2)

    for nombre, f, size in (("01_hosting_capacity", dibujar_hc, (8, 4.6)),
                            ("02_incremento_hc", dibujar_incremento, (7.5, 4.6)),
                            ("03_tiempo_resolucion", dibujar_tiempo, (8, 4.6)),
                            ("04_instancias_resueltas", dibujar_resueltas, (8, 4.6))):
        fig, ax = plt.subplots(figsize=size)
        f(ax)
        guardar(fig, nombre)

    fig, axs = plt.subplots(2, 2, figsize=(15, 9))
    for ax, f in zip(axs.ravel(), (dibujar_hc, dibujar_incremento, dibujar_tiempo, dibujar_resueltas)):
        f(ax)
    fig.suptitle("Robustez de los resultados en las redes de data/grid_tests (julio, 24 h, MIQCP exacto)", fontsize=13)
    fig.tight_layout()
    guardar(fig, "05_resumen_robustez")
    return guardadas


def imprimir_resumen(est: dict):
    print("\nEstadísticos por escenario (sobre las redes):")
    for e, v in est.items():
        hc, inc, t = v["HC_kW"], v["incremento_HC_pct"], v["tiempo_s"]
        txt = (f"  {ETIQUETAS[e]:<9} HC media {hc['media']:8.0f} | mediana {hc['mediana']:8.0f} | std {hc['desv_std']:7.0f} kW"
               if hc["n"] else f"  {ETIQUETAS[e]:<9} sin soluciones")
        if inc and inc["n"]:
            txt += f" | Δ% media {inc['media']:5.1f} med {inc['mediana']:5.1f} [p10 {inc['p10']:5.1f}, p90 {inc['p90']:5.1f}]"
        txt += f" | t med {t['mediana']:.1f}s p90 {t['p90']:.1f}s | resueltas {v['instancias_resueltas_pct']:.0f}%"
        print(txt)


# =============================================================================
# 6. MAIN
# =============================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description="Robustez de HC y BESS en las redes de data/grid_tests.")
    ap.add_argument("--redes", nargs="*", help="subconjunto: nombres (red_s42_001) o números (1 2 3)")
    ap.add_argument("--escenarios", nargs="*", choices=list(ESCENARIOS), default=list(ESCENARIOS))
    ap.add_argument("--time-limit", type=float, default=1800.0, help="[s] por instancia (default 1800)")
    ap.add_argument("--mip-gap", type=float, default=1e-4)
    ap.add_argument("--workers", type=int, default=WORKERS, help="instancias en paralelo (default 2 o $HC_WORKERS)")
    ap.add_argument("--threads", type=int, default=None, help="hilos de Gurobi por instancia (default: CPUs/workers)")
    ap.add_argument("--n-candidatas-bess", type=int, default=N_CANDIDATAS_BESS,
                    help="barras candidatas a BESS por red, sorteadas sin la slack (default 8)")
    ap.add_argument("--semilla-bess", type=int, default=SEMILLA_BESS, help="semilla del sorteo de candidatas")
    ap.add_argument("--mes", type=int, default=MES)
    ap.add_argument("--sin-limite-exportacion", action="store_true", help="quita el límite de 4.6 MW")
    ap.add_argument("--bess-binarias", action="store_true",
                    help="usa las binarias μ en vez de las ventanas carga (horas con sol) / descarga (el resto)")
    ap.add_argument("--rehacer", action="store_true", help="vuelve a resolver lo ya guardado")
    ap.add_argument("--solo-figuras", action="store_true", help="no resuelve: solo estadísticos y figuras")
    args = ap.parse_args()

    todas = listar_redes()
    if not todas:
        raise SystemExit(f"No hay redes en {GRID_TESTS_DIR}.")
    redes = seleccionar_redes(todas, args.redes)
    ajustes = {"mes": args.mes, "p_s_ref_pu": None if args.sin_limite_exportacion else P_S_REF_PU,
               "n_candidatas_bess": args.n_candidatas_bess, "semilla_bess": args.semilla_bess,
               "mip_gap": args.mip_gap, "time_limit": args.time_limit, "bess_ventanas": not args.bess_binarias,
               "threads": args.threads or max(1, (os.cpu_count() or 4) // max(1, args.workers))}

    errores = []
    if not args.solo_figuras:
        errores = resolver_todo(redes, args.escenarios, ajustes, max(1, args.workers), args.rehacer)

    df = cargar_tabla(redes if args.redes else None)
    if df.empty:
        print("No hay resultados guardados en", RESULTS_DIR)
        return 1
    est = estadisticos(df)
    guardar_consolidado(df, est, ajustes if not args.solo_figuras else None)
    imprimir_resumen(est)
    for p in figuras(df, est):
        if p.suffix == ".png":
            print("Figura:", os.path.relpath(p, BASE_DIR))
    print("Resultados:", os.path.relpath(RESULTS_DIR, BASE_DIR))
    if errores:
        print(f"OJO: {len(errores)} instancias fallaron y no se guardaron (se reintentan al volver a correr): {errores}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
