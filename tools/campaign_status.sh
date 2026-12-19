#!/usr/bin/env bash
# Resumo da saúde da campanha em poucas linhas, para conferência rápida (manual ou agendada).
# Cada linha começa com OK, AVISO ou PROBLEMA; a última diz o veredito geral.
# Uso: ~/rak/tools/campaign_status.sh
DATA=${DATA_DIR:-$HOME/rak/chirpstack-docker/data/uplinks}
PROM=${PROMETHEUS:-http://localhost:9090}
PKT_DIR=${PKT_FWD_DIR:-$HOME/sx1302_hal/packet_forwarder}
worst=OK
say() { echo "$1 $2"; case $1 in PROBLEMA) worst=PROBLEMA ;; AVISO) [ $worst = OK ] && worst=AVISO ;; esac; }
prom() { curl -s -m 5 "$PROM/api/v1/query" --data-urlencode "query=$1" 2>/dev/null; }
now=$(date +%s)

pgrep -f 'bash .*campaign_supervisor\.sh' >/dev/null && say OK "supervisor rodando" || say AVISO "supervisor não está rodando"
pgrep -f 'python3 .*run_campaign\.py --' >/dev/null && say OK "run_campaign rodando" || say PROBLEMA "run_campaign NÃO está rodando"
pgrep -f 'bash .*gateway_watchdog\.sh' >/dev/null && say OK "watchdog do gateway rodando" || say AVISO "watchdog do gateway não está rodando"
pgrep -x lora_pkt_fwd >/dev/null && say OK "lora_pkt_fwd rodando" || say PROBLEMA "lora_pkt_fwd NÃO está rodando"

age=$(prom 'time() - max(chirpstack_gateway_stats_last_seen_timestamp_seconds)' | python3 -c "import json,sys; r=json.load(sys.stdin)['data']['result']; print(int(float(r[0]['value'][1])) if r else '')" 2>/dev/null)
if [ -z "$age" ]; then say PROBLEMA "Prometheus sem dados do gateway (stack fora do ar?)"
elif [ "$age" -gt 120 ]; then say PROBLEMA "gateway sem estatísticas há ${age} s"
else say OK "gateway: última estatística há ${age} s"; fi

csv_age=$(( now - $(stat -c %Y "$DATA/uplinks.csv" 2>/dev/null || echo 0) ))
[ "$csv_age" -gt 180 ] && say PROBLEMA "CSV sem linhas novas há ${csv_age} s" || say OK "CSV atualizado há ${csv_age} s"

if [ -f "$DATA/progress.json" ]; then
    python3 - "$DATA/progress.json" "$now" <<'EOF'
import json, sys, datetime
p = json.load(open(sys.argv[1])); now = int(sys.argv[2])
eta = datetime.datetime.fromtimestamp(p["eta"]).strftime("%d/%m %H:%M")
stale = now - p["updated"]
level = "AVISO" if stale > 1800 and p["done"] < p["total"] else "OK"
print(f"{level} progresso {p['done']}/{p['total']} ({100*p['done']/p['total']:.0f}%), etapa {p['step'] or '-'}, fase {p['phase']} "
      f"{p['phase_done']}/{p['phase_total']}, fim ~{eta}; etapa mudou há {stale//60} min")
EOF
fi
last=$(tail -1 "$DATA/campanha_log.csv" 2>/dev/null)
echo "$last" | grep -qiE 'parou|gateway caiu|sem confirmacao' && say AVISO "última etapa com observação: $(echo "$last" | cut -d, -f1,8)"

low=$(prom 'chirpstack_device_battery_percent < 20 and on (device_id) (chirpstack_device_usb_powered == 0)' | python3 -c "import json,sys; print(' '.join(f\"{x['metric']['device_name']}={x['value'][1]}%\" for x in json.load(sys.stdin)['data']['result']))" 2>/dev/null)
[ -n "$low" ] && say AVISO "bateria baixa: $low"

for f in "$PKT_DIR/watchdog.log" "$DATA/supervisor.log"; do
    [ -f "$f" ] || continue
    n=$(awk -v since="$(date -u -d '-1 hour' +%FT%T)" 'substr($1,2,19) >= since' "$f" | grep -cE 'REINICIANDO|CAIU')
    [ "$n" -gt 0 ] && say AVISO "$(basename "$f"): $n reinício(s) na última hora — $(grep -E 'REINICIANDO|CAIU' "$f" | tail -1 | cut -c1-120)"
done
echo "VEREDITO: $worst"
