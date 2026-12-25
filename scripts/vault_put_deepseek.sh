#!/usr/bin/env bash
# Put the DeepSeek API key into Vault, where External Secrets Operator reads it
# for the product scout. Run it again to rotate the key.
#
#   scripts/vault_put_deepseek.sh [credentials file]
#
# Asks for a Vault token that may write platform/ (the root token from
# vault_bootstrap.sh works). Key and token go to the pod on stdin, so neither
# reaches argv, the shell history or this terminal.
set -euo pipefail

FILE="${1:-$HOME/.config/keys/credentials.txt}"
k(){ kubectl --context sentpul "$@"; }

KEY="$(python3 - "$FILE" <<'PY'
import re, sys
match = re.search(r'(?im)^\s*deepseek_api\s*[=:]\s*["\']?([^\s"\']+)', open(sys.argv[1]).read())
print(match.group(1) if match else "")
PY
)"
[ -n "$KEY" ] || { echo "no deepseek_api entry in $FILE" >&2; exit 1; }
# curl reads the header from stdin, for the same reason.
printf 'header = "Authorization: Bearer %s"\n' "$KEY" \
  | curl -sf -m 20 -K - -o /dev/null https://api.deepseek.com/models \
  || { echo "DeepSeek rejects this key; Vault not changed" >&2; exit 1; }

read -rsp "Vault token: " TOKEN; echo
printf '%s\n%s\n' "$TOKEN" "$KEY" | k -n vault exec -i vault-0 -- sh -c '
  read -r VAULT_TOKEN; read -r KEY
  export VAULT_TOKEN VAULT_ADDR=http://127.0.0.1:8200
  printf %s "$KEY" | vault kv put -mount=platform airflow/product-scout-deepseek api_key=- >/dev/null'

k -n airflow annotate externalsecret product-scout-deepseek force-sync="$(date +%s)" --overwrite >/dev/null
k -n airflow wait externalsecret/product-scout-deepseek --for=condition=Ready --timeout=60s
