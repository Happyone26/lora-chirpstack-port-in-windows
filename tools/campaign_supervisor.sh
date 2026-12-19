#!/usr/bin/env bash
# Roda o run_campaign.py e o retoma sozinho se ele cair por um erro (qualquer código de saída
# diferente de 0 = campanha completa e 130 = Ctrl+C do usuário). Cada retomada começa na etapa
# seguinte à última linha do campanha_log.csv; a etapa interrompida é refeita.
#
# Uso (na janela 1 do tmux, com CHIRPSTACK_TOKEN exportado):
#     ~/rak/tools/campaign_supervisor.sh --plan SABP --eds 1-8 --confirm-timeout 45 --attempts 6
# Sem --start-at, a 1ª execução também usa a última linha do log (para continuar uma campanha).
# Para começar uma campanha NOVA, passe --start-at com a 1ª etapa (ex.: --start-at S_ED01_SF07),
# porque o log guarda campanhas antigas com os mesmos rótulos.
# Ctrl+C encerra tudo (o run_campaign coloca os EDs em standby).

set -u
TOOLS=$(cd "$(dirname "$0")" && pwd)
MAX_RESTARTS=${MAX_RESTARTS:-30}

# Separa --start-at (só vale para a 1ª execução) e --data-dir (para achar o log) dos demais argumentos.
base=() start_at="" data_dir="$HOME/rak/chirpstack-docker/data/uplinks"
while [ $# -gt 0 ]; do
    case "$1" in
        --start-at) start_at="$2"; shift 2 ;;
        --data-dir) data_dir="$2"; base+=("$1" "$2"); shift 2 ;;
        *) base+=("$1"); shift ;;
    esac
done
camp_log="$data_dir/campanha_log.csv"
sup_log="$data_dir/supervisor.log"

log() { echo "[$(date -u +%FT%TZ)] supervisor: $*" | tee -a "$sup_log"; }

# Ctrl+C sempre encerra o supervisor, mesmo quando o run_campaign trata o sinal e sai "normalmente"
# (o bash só pararia sozinho se o processo filho morresse pelo sinal).
trap 'log "interrompido pelo usuário (Ctrl+C)"; exit 130' INT TERM

next_step() {
    # Etapa seguinte à última concluída; DONE se o plano acabou; vazio se o log não é deste plano.
    local last labels
    last=$(tail -1 "$camp_log" 2>/dev/null | cut -d, -f1 | tr -d ' \r')
    labels=$(python3 "$TOOLS/run_campaign.py" "${base[@]}" --dry-run | grep -oP '^  \K[SABP]_[^:]+')
    if [ "$last" = "$(echo "$labels" | tail -1)" ]; then echo DONE
    else echo "$labels" | grep -A1 -x "$last" | tail -n +2 | head -1
    fi
}

restarts=0
while true; do
    if [ -n "$start_at" ]; then next="$start_at"; start_at=""; else next=$(next_step); fi
    if [ "$next" = DONE ]; then log "campanha completa (última etapa do plano já está no log)"; exit 0; fi
    if [ -z "$next" ]; then
        log "a última linha do log ($(tail -1 "$camp_log" | cut -d, -f1)) não é deste plano; rode com --start-at"
        exit 1
    fi
    log "iniciando run_campaign em $next (retomadas automáticas até agora: $restarts)"
    python3 "$TOOLS/run_campaign.py" "${base[@]}" --start-at "$next"
    code=$?
    case $code in
        0)   log "campanha completa"; exit 0 ;;
        130) log "interrompida pelo usuário (Ctrl+C)"; exit 130 ;;
    esac
    restarts=$((restarts + 1))
    if [ "$restarts" -gt "$MAX_RESTARTS" ]; then
        log "run_campaign caiu de novo (código $code) e já foram $MAX_RESTARTS retomadas; desistindo"
        exit 1
    fi
    # Espera crescente (30, 60, 120, ... até 300 s): se algo ficou fora do ar (ex.: ChirpStack), não
    # gasta todas as retomadas em poucos minutos.
    delay=$(( ${RESTART_DELAY:-30} << (restarts - 1 < 4 ? restarts - 1 : 4) ))
    (( delay > 300 )) && delay=300
    log "run_campaign CAIU (código $code); retomando em $delay s a partir da última etapa concluída"
    sleep "$delay"
done
