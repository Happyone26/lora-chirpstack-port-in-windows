#!/usr/bin/env bash
# Roda o lora_pkt_fwd e o reinicia sozinho se ele travar.
#
# O driver do concentrador (sx1302_hal, loragw_mcu.c) lê a USB com read() bloqueante e sem tempo
# limite: se uma resposta do concentrador se perde, o lora_pkt_fwd fica parado para sempre
# (continua mostrando "PULL_ACK", mas para de imprimir estatísticas e de encaminhar pacotes).
# Aconteceu em 28/11/2026 às 16:49 UTC. Este script reinicia o processo quando passa
# --timeout segundos sem um relatório de estatísticas ("##### END #####", a cada 30 s).
#
# Uso (na janela 0 do tmux, no lugar de "sudo ./lora_pkt_fwd"), SEM sudo: o RAK7371 é USB, o
# lora_pkt_fwd só precisa da porta serial (grupo dialout) — o reset por GPIO que exige root é só
# para gateways SPI. Sem sudo, o próprio usuário (e o Claude) consegue reiniciar os processos.
#     ~/rak/tools/gateway_watchdog.sh
# Variáveis opcionais: TIMEOUT=90 (s sem estatística), GRACE=120 (s de partida antes de vigiar),
#     PKT_FWD_DIR (pasta do lora_pkt_fwd), PKT_FWD (executável), LOG (eventos do watchdog).
# Ctrl+C encerra o watchdog e o lora_pkt_fwd.

TIMEOUT=${TIMEOUT:-90}
GRACE=${GRACE:-120}
PKT_FWD_DIR=${PKT_FWD_DIR:-/home/rian_antunes/sx1302_hal/packet_forwarder}
PKT_FWD=${PKT_FWD:-./lora_pkt_fwd}
LOG=${LOG:-$PKT_FWD_DIR/watchdog.log}
HB=""

log() { echo "[$(date -u +%FT%TZ)] watchdog: $*" | tee -a "$LOG"; }

child=""
cleanup() {
    [ -n "$child" ] && kill -9 "$child" 2>/dev/null
    [ -n "$HB" ] && rm -f "$HB"
    log "encerrado pelo usuário"
    exit 0
}
trap cleanup INT TERM

cd "$PKT_FWD_DIR" || { echo "pasta $PKT_FWD_DIR não existe"; exit 1; }
# Nunca mata um lora_pkt_fwd que não foi este script que iniciou: se já há um rodando, recusa.
if pgrep -x "$(basename "$PKT_FWD")" >/dev/null; then
    echo "Já existe um $(basename "$PKT_FWD") rodando. Encerre-o antes (pkill -9 -x $(basename "$PKT_FWD"); se ele foi iniciado com sudo: sudo pkill -9 -x $(basename "$PKT_FWD")) e rode de novo."
    exit 1
fi

HB=$(mktemp /tmp/gw_watchdog_hb.XXXXXX)
restarts=0
while true; do
    touch "$HB"
    # stdbuf -oL: saída linha a linha (num pipe o printf usaria buffer e os relatórios atrasariam).
    stdbuf -oL "$PKT_FWD" > >(while IFS= read -r line; do
        printf '%s\n' "$line"
        [[ $line == "##### END #####" ]] && touch "$HB"
    done) 2>&1 &
    child=$!
    started=$(date +%s)
    log "lora_pkt_fwd iniciado (pid $child, reinícios até agora: $restarts)"

    reason=""
    while true; do
        sleep 5
        if ! kill -0 "$child" 2>/dev/null; then
            wait "$child"; reason="o processo saiu (código $?)"
            break
        fi
        now=$(date +%s)
        age=$(( now - $(stat -c %Y "$HB") ))
        if (( now - started > GRACE && age > TIMEOUT )); then
            reason="${age} s sem relatório de estatísticas (driver travado na USB)"
            kill -9 "$child" 2>/dev/null; wait "$child" 2>/dev/null
            break
        fi
    done
    restarts=$((restarts + 1))
    log "REINICIANDO: $reason"
    sleep 5
done
