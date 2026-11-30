#!/usr/bin/env bash
set -euo pipefail

# One-click Cloudflare Workers + D1 deployment script for TraceTogether
cd "$(dirname "$0")"

if [[ ! -d node_modules ]]; then
  echo "[1/5] Installing wrangler & TypeScript dependencies..."
  npm install
fi

echo "[2/5] Checking Cloudflare login..."
if ! npx wrangler whoami >/dev/null 2>&1; then
  echo "Opening browser for Cloudflare login..."
  npx wrangler login
fi

if grep -q "REPLACE_WITH_YOUR_D1_DATABASE_ID" wrangler.toml; then
  echo "[3/5] Creating Cloudflare D1 database 'tracetogether-db'..."
  OUT="$(npx wrangler d1 create tracetogether-db 2>&1)"
  echo "$OUT"
  DB_ID="$(echo "$OUT" | grep -Eo '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' | head -n 1 || true)"
  if [[ -z "$DB_ID" ]]; then
    echo "Database may already exist. Looking up existing D1 database ID..."
    DB_ID="$(npx wrangler d1 list --json | node -e "const d=JSON.parse(require('fs').readFileSync(0,'utf8')); const m=d.find(x=>x.name==='tracetogether-db'); if(m) console.log(m.uuid);")"
  fi
  if [[ -z "$DB_ID" ]]; then
    echo "Error: Could not resolve D1 database_id. Please paste it into worker/wrangler.toml manually."
    exit 1
  fi
  node -e "const fs=require('fs'); const t=fs.readFileSync('wrangler.toml','utf8').replace('REPLACE_WITH_YOUR_D1_DATABASE_ID', process.argv[1]); fs.writeFileSync('wrangler.toml', t);" "$DB_ID"
  echo "Updated wrangler.toml with database_id=$DB_ID"
fi

echo "[4/5] Applying D1 schema..."
npx wrangler d1 execute tracetogether-db --remote --file=./schema.sql

echo "[5/5] Setting ingest secret (skip if already set) & deploying Worker..."
if [[ -n "${TRACETOGETHER_INGEST_TOKEN:-}" ]]; then
  printf "%s" "$TRACETOGETHER_INGEST_TOKEN" | npx wrangler secret put TRACETOGETHER_INGEST_TOKEN
else
  echo "Tip: Set secret via: npx wrangler secret put TRACETOGETHER_INGEST_TOKEN"
fi
if [[ -n "${TRACETOGETHER_ADMIN_TOKEN:-}" ]]; then
  printf "%s" "$TRACETOGETHER_ADMIN_TOKEN" | npx wrangler secret put TRACETOGETHER_ADMIN_TOKEN
fi

npx wrangler deploy
echo "Done! Your TraceTogether dashboard + API is live on Cloudflare Workers."
