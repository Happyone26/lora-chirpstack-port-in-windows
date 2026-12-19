#!/usr/bin/env python3
"""Monta a "linha do tempo contínua" da campanha para o dashboard
"Campanha em sequência" do Grafana.

As etapas da campanha atual (desde o último S_ED01_SF07 do campanha_log.csv)
são colocadas uma colada na outra, sem as pausas entre elas (noites, quedas de
energia, Ctrl+C). O tempo DENTRO de cada etapa é preservado. O eixo X do
dashboard é o tempo acumulado de medição: 01/01/2000 00:00 UTC = início.

Só entra a última execução de cada etapa: tentativas interrompidas e refeitas
(ex.: A_N05_SF08 de 05/12) ficam de fora; uma etapa refeita depois com
run_campaign.py --only entra na posição original, com a medição nova. A etapa em andamento entra até o
último pacote recebido.

Grava no Postgres do stack (banco "campanha", lido pelo Grafana com o usuário
somente-leitura grafana_campanha). Pode rodar com a campanha em andamento: só
lê os CSVs, não mexe no exporter nem na medição.

Métricas, iguais às do analyze_collisions.py:
  PDR por ED e etapa = FCnts únicos / (únicos + buracos de FCnt), sem contar o
      buraco do 1º pacote de cada ED na etapa (pertence ao período anterior);
  colisão medida     = 1 - PDR / PDR do mesmo ED e SF quando estava sozinho
      (etapas com 1 ED), só nas fases A e B, limitada a 0..100 %;
  Pure ALOHA         = coluna aloha_ref_percent do exporter (igual ao painel principal).
Também marca "quedas do gateway": nenhum pacote de nenhum ED por mais de
--gap-s segundos dentro de uma etapa com 2 ou mais EDs (com 1 ED só, o silêncio
pode ser perda de rádio, ex.: fase P em potência baixa).

Uso:
    ./campaign_timeline.py              # atualiza uma vez
    ./campaign_timeline.py --watch 300  # atualiza a cada 5 min (Ctrl+C para sair)
"""
import argparse
import csv
import io
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

DATA = os.path.expanduser("~/rak/chirpstack-docker/data/uplinks")
ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
FIRST_STEP = "S_ED01_SF07"
DB = "campanha"
RO_USER, RO_PASS = "grafana_campanha", "campanha"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS pacotes (
  vt timestamptz NOT NULL, t_real timestamptz NOT NULL, step text NOT NULL, fase text NOT NULL,
  device_name text NOT NULL, sf int, rssi real, snr real, data_len int, aloha_pct real,
  channel int, f_cnt bigint, tx_power_index int);
CREATE INDEX IF NOT EXISTS pacotes_vt ON pacotes (vt);
CREATE TABLE IF NOT EXISTS etapas (
  ordem int PRIMARY KEY, step text NOT NULL, fase text NOT NULL, vt_inicio timestamptz NOT NULL,
  vt_fim timestamptz NOT NULL, real_inicio timestamptz NOT NULL, real_fim timestamptz NOT NULL,
  em_andamento boolean NOT NULL, observacoes text);
CREATE TABLE IF NOT EXISTS etapa_ed (
  step text NOT NULL, fase text NOT NULL, device_name text NOT NULL, sf int,
  vt_inicio timestamptz NOT NULL, vt_fim timestamptz NOT NULL, n_eds int, recebidos int,
  perdidos int, pdr real, pdr_sozinho real, colisao_medida real, rssi_medio real, snr_medio real);
CREATE TABLE IF NOT EXISTS quedas (
  vt_inicio timestamptz NOT NULL, vt_fim timestamptz NOT NULL, step text, duracao_s real,
  real_inicio timestamptz);
GRANT USAGE ON SCHEMA public TO {RO_USER};
GRANT SELECT ON ALL TABLES IN SCHEMA public TO {RO_USER};
"""


def ts(s):
    return datetime.fromisoformat(s.strip().replace("Z", "+00:00"))


def num(v, cast=float):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def iso(d):
    return d.isoformat()


def psql(container, db, sql, stdin_data=None):
    cmd = ["docker", "exec", "-i", container, "psql", "-q", "-U", "chirpstack", "-d", db,
           "-v", "ON_ERROR_STOP=1", "-X"]
    if stdin_data is None:
        cmd += ["-Atc", sql]
        inp = None
    else:
        inp = sql + stdin_data
    r = subprocess.run(cmd, input=inp, text=True, capture_output=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"psql falhou: {r.stderr.strip()}")
    return r.stdout


def ensure_db(container):
    if not psql(container, "chirpstack", f"SELECT 1 FROM pg_database WHERE datname='{DB}'").strip():
        psql(container, "chirpstack", f"CREATE DATABASE {DB}")
    if not psql(container, "chirpstack", f"SELECT 1 FROM pg_roles WHERE rolname='{RO_USER}'").strip():
        psql(container, "chirpstack", f"CREATE ROLE {RO_USER} LOGIN PASSWORD '{RO_PASS}'")
    psql(container, DB, SCHEMA)


def load_steps(data_dir):
    with open(os.path.join(data_dir, "campanha_log.csv"), newline="") as f:
        log = [{k.strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(f)]
    starts = [i for i, r in enumerate(log) if r["step"] == FIRST_STEP]
    if not starts:
        raise SystemExit(f"{FIRST_STEP} não está no campanha_log.csv")
    last, first_pos = {}, {}
    for pos, r in enumerate(log[starts[-1]:]):
        last[r["step"]] = r  # etapa registrada mais de uma vez (refeita com --only): vale a última...
        first_pos.setdefault(r["step"], pos)  # ...mas ela fica na posição original da sequência
    steps = sorted(({"step": r["step"], "inicio": ts(r["inicio_utc"]), "fim": ts(r["fim_utc"]),
                     "obs": r.get("observacoes", ""), "andamento": False} for r in last.values()),
                   key=lambda s: first_pos[s["step"]])
    return steps


def build(data_dir, gap_s):
    steps = load_steps(data_dir)
    t0, t_last_done = steps[0]["inicio"], max(s["fim"] for s in steps)
    try:
        current = open(os.path.join(data_dir, "current_step")).read().strip()
    except OSError:
        current = ""

    rows_by_step = defaultdict(list)
    with open(os.path.join(data_dir, "uplinks.csv"), newline="") as f:
        for r in csv.DictReader(f):
            if r["step"] and r["timestamp"] >= t0.strftime("%Y-%m-%dT%H:%M:%S"):
                r["_t"] = ts(r["timestamp"])
                rows_by_step[r["step"]].append(r)

    known = {s["step"] for s in steps}
    if current and current not in known:
        cur_rows = [r for r in rows_by_step.get(current, []) if r["_t"] > t_last_done]
        if cur_rows:
            steps.append({"step": current, "inicio": min(r["_t"] for r in cur_rows),
                          "fim": max(r["_t"] for r in cur_rows), "obs": "em andamento", "andamento": True})

    pacotes, etapas, etapa_ed, quedas = [], [], [], []
    groups = {}
    offset = timedelta(0)
    for ordem, s in enumerate(steps, 1):
        vt0 = ORIGIN + offset
        vt = lambda t: vt0 + (t - s["inicio"])  # noqa: E731
        rows = sorted((r for r in rows_by_step.get(s["step"], []) if s["inicio"] <= r["_t"] <= s["fim"]),
                      key=lambda r: r["_t"])
        fase = s["step"][0]
        etapas.append([ordem, s["step"], fase, iso(vt0), iso(vt(s["fim"])), iso(s["inicio"]), iso(s["fim"]),
                       "t" if s["andamento"] else "f", s["obs"]])
        n_eds = len({r["dev_eui"] for r in rows})
        seen = set()
        for r in rows:
            pacotes.append([iso(vt(r["_t"])), iso(r["_t"]), s["step"], fase, r["device_name"], r["sf"],
                            r["rssi_dbm"], r["snr_db"], r["data_len"], r["aloha_ref_percent"], r["channel"],
                            r["f_cnt"], r["tx_power_index"]])
            key = (s["step"], r["device_name"], r["sf"])
            g = groups.setdefault(key, {"ordem": ordem, "fase": fase, "n_eds": n_eds, "fcnts": set(), "lost": 0,
                                        "rssi": [], "snr": [], "vt0": iso(vt0), "vt1": iso(vt(s["fim"]))})
            if r["dev_eui"] in seen:
                g["lost"] += num(r["fcnt_gap"], int) or 0
            seen.add(r["dev_eui"])
            if r["f_cnt"]:
                g["fcnts"].add(int(r["f_cnt"]))
            for k, col in (("rssi", "rssi_dbm"), ("snr", "snr_db")):
                v = num(r[col])
                if v is not None:
                    g[k].append(v)
        # Com um ED só, silêncio pode ser perda de rádio real (ex.: fase P em -1 dBm), não queda do gateway.
        for a, b in zip(rows, rows[1:]) if n_eds >= 2 else ():
            dur = (b["_t"] - a["_t"]).total_seconds()
            if dur > gap_s:
                quedas.append([iso(vt(a["_t"])), iso(vt(b["_t"])), s["step"], f"{dur:.0f}", iso(a["_t"])])
        offset += s["fim"] - s["inicio"]

    alone = defaultdict(lambda: [0, 0])
    for (step, dev, sf), g in groups.items():
        if g["n_eds"] == 1:
            alone[(dev, sf)][0] += len(g["fcnts"])
            alone[(dev, sf)][1] += len(g["fcnts"]) + g["lost"]
    for (step, dev, sf), g in sorted(groups.items(), key=lambda kv: kv[1]["ordem"]):
        rx, lost = len(g["fcnts"]), g["lost"]
        pdr = 100 * rx / (rx + lost) if rx + lost else None
        a_rx, a_tot = alone[(dev, sf)]
        pdr_alone = 100 * a_rx / a_tot if a_tot else None
        col = None
        if g["fase"] in "AB" and pdr is not None and pdr_alone:
            col = min(100.0, max(0.0, 100 * (1 - pdr / pdr_alone)))
        mean = lambda xs: f"{sum(xs) / len(xs):.2f}" if xs else ""  # noqa: E731
        etapa_ed.append([step, g["fase"], dev, sf, g["vt0"], g["vt1"], g["n_eds"], rx, lost,
                         "" if pdr is None else f"{pdr:.2f}", "" if pdr_alone is None else f"{pdr_alone:.2f}",
                         "" if col is None else f"{col:.2f}", mean(g["rssi"]), mean(g["snr"])])
    return pacotes, etapas, etapa_ed, quedas, offset


def to_csv(rows):
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    return buf.getvalue()


def upload(container, pacotes, etapas, etapa_ed, quedas):
    sql = "BEGIN;\nTRUNCATE pacotes, etapas, etapa_ed, quedas;\n"
    data = ""
    for table, cols, rows in (
        ("pacotes", "vt,t_real,step,fase,device_name,sf,rssi,snr,data_len,aloha_pct,channel,f_cnt,tx_power_index", pacotes),
        ("etapas", "ordem,step,fase,vt_inicio,vt_fim,real_inicio,real_fim,em_andamento,observacoes", etapas),
        ("etapa_ed", "step,fase,device_name,sf,vt_inicio,vt_fim,n_eds,recebidos,perdidos,pdr,pdr_sozinho,"
                     "colisao_medida,rssi_medio,snr_medio", etapa_ed),
        ("quedas", "vt_inicio,vt_fim,step,duracao_s,real_inicio", quedas),
    ):
        data += f"COPY {table} ({cols}) FROM STDIN WITH (FORMAT csv, NULL '');\n{to_csv(rows)}\\.\n"
    psql(container, DB, sql, data + "COMMIT;\n")


def run_once(args):
    pacotes, etapas, etapa_ed, quedas, total = build(args.data_dir, args.gap_s)
    ensure_db(args.container)
    upload(args.container, pacotes, etapas, etapa_ed, quedas)
    h = total.total_seconds() / 3600
    print(f"[{datetime.now():%H:%M:%S}] {len(etapas)} etapas, {len(pacotes)} pacotes, "
          f"{len(quedas)} quedas do gateway; tempo de medição acumulado {h:.1f} h "
          f"(eixo do dashboard: 01/01 00:00 até {(ORIGIN + total):%d/%m %H:%M})", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=DATA)
    ap.add_argument("--container", default="chirpstack-docker-postgres-1")
    ap.add_argument("--gap-s", type=float, default=45, help="silêncio total que conta como queda do gateway")
    ap.add_argument("--watch", type=int, metavar="SEG", help="repete a cada SEG segundos")
    args = ap.parse_args()
    while True:
        try:
            run_once(args)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            if not args.watch:
                raise SystemExit(f"erro: {e}")
            print(f"[{datetime.now():%H:%M:%S}] erro (tento de novo): {e}", file=sys.stderr, flush=True)
        if not args.watch:
            return
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
