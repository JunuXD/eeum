set dotenv-load := true

SERVER_URL := env_var_or_default("SERVER_URL", "https://eeum.elhye.com")
COMPOSE_PROJECT := env_var_or_default("COMPOSE_PROJECT", "eeum")
RELEASE_TAG := env_var_or_default("RELEASE_TAG", "latest")

default:
  @just --list

deploy: backend extension-zips

release: extension-zips generated-clean
  @if gh release view {{RELEASE_TAG}} >/dev/null 2>&1; then \
    gh release edit {{RELEASE_TAG}} \
      --title "eeum extension latest" \
      --notes "Built with SERVER_URL={{SERVER_URL}}" \
      --latest; \
  else \
    gh release create {{RELEASE_TAG}} \
      --title "eeum extension latest" \
      --notes "Built with SERVER_URL={{SERVER_URL}}" \
      --latest; \
  fi
  gh release upload {{RELEASE_TAG}} \
    dist/eeum-extension.zip \
    dist/eeum-benchmark-extension.zip \
    --clobber

backend:
  cd server && docker compose -f docker-compose.prod.yml --project-name {{COMPOSE_PROJECT}} up -d --build

crawler-service:
  cd server && python -m tools.crawler_service

extension-build:
  npm ci
  npm run build

generated-clean: extension-build
  git diff --exit-code -- extension/generated/shared.js benchmark-extension/generated/shared.js

extension-zips: extension-build
  python3 scripts/build_extension_zips.py --server-url "{{SERVER_URL}}"
