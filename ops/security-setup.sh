#!/usr/bin/env bash
# Uso: ops/security-setup.sh <fail2ban|clamav|suricata|status> [IPs confiáveis do fail2ban...]
# Instala UM controle de segurança por vez no servidor. Não atualiza outros pacotes nem reinicia
# outros serviços (needrestart suspenso) e compara os serviços ativos antes e depois.
#   fail2ban  bloqueia quem erra a senha do SSH várias vezes (IPS)
#   clamav    antivírus: assinaturas atualizadas e varredura diária de madrugada (só relata, não apaga)
#   suricata  detecção de invasão na placa de rede (IDS), em modo escuta: não bloqueia tráfego
set -euo pipefail

log() { printf '%s [security-setup] %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die() { log "ERRO: $*"; exit 1; }
running() { systemctl list-units --type=service --state=running --no-legend --plain | awk '{print $1}' | sort; }
containers() { sudo docker ps --format '{{.Names}}' | sort; }
apt_install() {
  sudo apt-get update -q >/dev/null
  # simula antes: nada instalado pode ser removido
  if sudo apt-get install -s --no-install-recommends "$@" | grep -q '^Remv'; then
    die "a instalação removeria pacotes; nada foi feito"
  fi
  sudo env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 \
    apt-get install -y -q --no-install-recommends "$@" >/dev/null
}

setup_fail2ban() {
  local ignore="127.0.0.1/8 ::1 $*"
  [[ "$ignore" =~ ^[0-9a-fA-F.:/\ ]+$ ]] || die "IP confiável inválido"
  apt_install fail2ban python3-systemd
  sudo tee /etc/fail2ban/jail.d/print3d.local >/dev/null <<CONF
[DEFAULT]
ignoreip = ${ignore}
bantime = 1h
findtime = 10m
maxretry = 6
bantime.increment = true
bantime.maxtime = 1w

[sshd]
enabled = true
backend = systemd
CONF
  sudo fail2ban-client -t >/dev/null
  sudo systemctl enable -q fail2ban
  sudo systemctl restart fail2ban
  sleep 3
  sudo fail2ban-client status sshd
}

setup_clamav() {
  apt_install clamav clamav-freshclam
  sudo install -d -m 750 /var/log/print3d-security
  for _ in $(seq 1 40); do
    compgen -G '/var/lib/clamav/daily.c?d' >/dev/null && compgen -G '/var/lib/clamav/main.c?d' >/dev/null && break
    sleep 5
  done
  compgen -G '/var/lib/clamav/main.c?d' >/dev/null || die "assinaturas não baixaram (ver clamav-freshclam)"
  sudo tee /etc/systemd/system/print3d-clamscan.service >/dev/null <<'CONF'
[Unit]
Description=Varredura diária do antivírus (só relata)
[Service]
Type=oneshot
Nice=19
IOSchedulingClass=idle
MemoryMax=3G
# 1 = encontrou ameaça: a unidade fica "failed" e aparece no status
ExecStart=/usr/bin/clamscan -ri --max-filesize=50M --max-scansize=200M --exclude-dir=^/(proc|sys|dev|run) --exclude-dir=node_modules --exclude-dir=^/var/lib/(postgresql|docker/overlay2|clamav) --log=/var/log/print3d-security/clamscan.log /home /root /tmp /var/tmp /srv /opt /var/www /etc /usr/local
CONF
  sudo tee /etc/systemd/system/print3d-clamscan.timer >/dev/null <<'CONF'
[Unit]
Description=Varredura diária do antivírus
[Timer]
OnCalendar=*-*-* 06:30:00 UTC
RandomizedDelaySec=15m
Persistent=true
[Install]
WantedBy=timers.target
CONF
  sudo tee /etc/logrotate.d/print3d-security >/dev/null <<'CONF'
/var/log/print3d-security/*.log {
  weekly
  rotate 12
  compress
  missingok
  notifempty
}
CONF
  sudo systemctl daemon-reload
  sudo systemctl enable -q --now print3d-clamscan.timer clamav-freshclam
  # prova de que detecta: arquivo de teste padrão EICAR (inofensivo)
  local probe out
  probe="$(mktemp -d)"
  # shellcheck disable=SC2016
  printf '%s%s' 'X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-' 'ANTIVIRUS-TEST-FILE!$H+H*' > "${probe}/eicar.txt"
  out="$(clamscan --no-summary "${probe}/eicar.txt" || true)"
  rm -f "${probe}/eicar.txt"; rmdir "$probe"
  grep -qi eicar <<<"$out" || die "o antivírus não detectou o arquivo de teste"
  log "antivírus detectou o arquivo de teste"
}

setup_suricata() {
  local iface ip
  iface="$(ip route show default | awk '{for (i=1;i<NF;i++) if ($i=="dev") {print $(i+1); exit}}')"
  ip="$(ip -4 -o addr show dev "$iface" | awk '{split($4,a,"/"); print a[1]; exit}')"
  [[ -n "$iface" && -n "$ip" ]] || die "não achei a placa de rede pública"
  apt_install suricata suricata-update jq
  sudo install -d /etc/systemd/system/suricata.service.d
  sudo tee /etc/systemd/system/suricata.service.d/print3d.conf >/dev/null <<CONF
[Service]
Type=simple
PIDFile=
ExecStart=
ExecStart=/usr/bin/suricata -c /etc/suricata/suricata.yaml --af-packet=${iface} --set vars.address-groups.HOME_NET=[${ip}/32,172.16.0.0/12]
ExecReload=
ExecReload=/bin/kill -USR2 \$MAINPID
MemoryMax=2G
Nice=5
Restart=on-failure
CONF
  sudo tee /etc/systemd/system/print3d-suricata-rules.service >/dev/null <<'CONF'
[Unit]
Description=Atualiza as regras do IDS
[Service]
Type=oneshot
ExecStart=/usr/bin/suricata-update --no-test --no-reload
ExecStartPost=/usr/bin/systemctl reload suricata
CONF
  sudo tee /etc/systemd/system/print3d-suricata-rules.timer >/dev/null <<'CONF'
[Unit]
Description=Atualiza as regras do IDS todo dia
[Timer]
OnCalendar=*-*-* 05:30:00 UTC
RandomizedDelaySec=15m
Persistent=true
[Install]
WantedBy=timers.target
CONF
  sudo tee /etc/logrotate.d/suricata >/dev/null <<'CONF'
/var/log/suricata/*.log /var/log/suricata/*.json {
  daily
  maxsize 200M
  rotate 14
  compress
  missingok
  notifempty
  copytruncate
}
CONF
  sudo suricata-update --no-test --no-reload >/dev/null 2>&1 || die "regras do IDS não baixaram"
  # as regras do suricata-update ficam em /var/lib/suricata/rules
  sudo sed -i 's#^default-rule-path:.*#default-rule-path: /var/lib/suricata/rules#' /etc/suricata/suricata.yaml
  sudo suricata -T -c /etc/suricata/suricata.yaml >/dev/null 2>&1 || die "configuração do IDS inválida"
  sudo systemctl daemon-reload
  sudo systemctl enable -q suricata print3d-suricata-rules.timer
  sudo systemctl start print3d-suricata-rules.timer
  sudo systemctl restart suricata
  sleep 45
  systemctl is-active -q suricata || { sudo journalctl -u suricata -n 20 --no-pager >&2; die "o IDS não ficou no ar"; }
}

show_status() {
  local unit
  for unit in ufw fail2ban clamav-freshclam print3d-clamscan.timer suricata print3d-suricata-rules.timer; do
    printf '%-32s %s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
  done
  printf '%-32s %s\n' "última varredura" "$(systemctl show print3d-clamscan -p Result --value 2>/dev/null)"
  sudo tail -n 12 /var/log/print3d-security/clamscan.log 2>/dev/null || true
  sudo fail2ban-client status sshd 2>/dev/null | grep -iE 'total|currently' || true
  echo "regras do IDS: $(sudo grep -c '^alert' /var/lib/suricata/rules/suricata.rules 2>/dev/null || echo 0)"
  echo "alertas do IDS de hoje (mais frequentes):"
  sudo cat /var/log/suricata/eve.json 2>/dev/null \
    | jq -r 'select(.event_type=="alert") | "\(.alert.severity) \(.alert.signature)"' 2>/dev/null \
    | sort | uniq -c | sort -rn | awk 'NR<=10' || true
  free -m | sed -n 2p
}

ACTION="${1:-}"; shift || true
case "$ACTION" in
  status) show_status; exit 0 ;;
  fail2ban|clamav|suricata) ;;
  *) die "uso: security-setup.sh <fail2ban|clamav|suricata|status>" ;;
esac
sudo -n true 2>/dev/null || die "precisa de sudo"

BEFORE="$(running)"; CBEFORE="$(containers)"
"setup_${ACTION}" "$@"
LOST="$(comm -23 <(echo "$BEFORE") <(running) | grep -vE '^(fail2ban|clamav|suricata|user@|apt-|packagekit|fwupd)' || true)"
CLOST="$(comm -23 <(echo "$CBEFORE") <(containers) || true)"
[[ -z "$LOST$CLOST" ]] || die "serviços que pararam durante a instalação: ${LOST} ${CLOST}"
log "${ACTION} pronto; $(wc -l <<<"$BEFORE") serviços e $(wc -l <<<"$CBEFORE") containers conferidos, nenhum caiu"
