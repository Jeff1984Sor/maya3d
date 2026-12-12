#!/usr/bin/env bash
# Uso: ops/ssh-keys-only.sh <apply|confirm|revert>
# Desliga a entrada por senha no SSH (só chave). `apply` volta sozinho em 5 minutos se ninguém
# rodar `confirm` a partir de uma conexão NOVA por chave: evita ficar trancado para fora.
# Conexões abertas não caem (reload, não restart) e o túnel da SEFAZ continua valendo.
set -euo pipefail

CONF=/etc/ssh/sshd_config.d/00-somente-chave.conf # 00-: no sshd vale a primeira definição lida
UNIT=ssh-keys-only-revert

log() { printf '%s [ssh-keys-only] %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die() { log "ERRO: $*"; exit 1; }
effective() { sudo sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|pubkeyauthentication|gatewayports) '; }
stop_timer() { sudo systemctl stop "${UNIT}.timer" 2>/dev/null || true; }

sudo -n true 2>/dev/null || die "precisa de sudo"
case "${1:-}" in
  apply)
    [[ -s "${HOME}/.ssh/authorized_keys" ]] || die "$(whoami) não tem chave cadastrada"
    stop_timer
    sudo systemd-run --quiet --unit="$UNIT" --on-active=5min \
      /bin/sh -c "rm -f ${CONF}; systemctl reload ssh"
    printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' \
      | sudo tee "$CONF" >/dev/null
    sudo sshd -t || { sudo rm -f "$CONF"; stop_timer; die "configuração inválida, nada mudou"; }
    sudo systemctl reload ssh
    effective
    log "aplicado; confirme por uma conexão nova em até 5 minutos"
    ;;
  confirm)
    sudo test -f "$CONF" || die "nada a confirmar (já voltou ou não foi aplicado)"
    stop_timer
    effective
    log "confirmado: entrada só por chave"
    ;;
  revert)
    stop_timer
    sudo rm -f "$CONF"
    sudo systemctl reload ssh
    effective
    log "senha liberada de novo"
    ;;
  *) die "uso: ssh-keys-only.sh <apply|confirm|revert>" ;;
esac
