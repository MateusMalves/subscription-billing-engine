# Subscription Billing Engine

Motor de billing de assinaturas em Python (FastAPI + SQLAlchemy 2.0 +
Alembic + PostgreSQL/SQLite): planos, assinaturas com trial, troca de plano
com proration, geração idempotente de faturas, tentativas de pagamento
simuladas, dunning (retries com backoff) e ciclo de billing que avança
períodos, marca faturas vencidas e cancela após o período de graça.

Dinheiro é sempre inteiro em centavos; taxas são basis points (bps).
Arredondamento é `ROUND_HALF_UP` via `Decimal`, determinístico entre bancos.

## O que demonstra

- **Modelagem**: `Customer`, `Plan`, `Subscription`, `Invoice`,
  `InvoiceLineItem`, `PaymentAttempt` com FKs, enum de status e constraint
  única `(subscription_id, period_start)` em `invoices` — a guarda real
  contra fatura duplicada quando dois workers disputam o mesmo período.
- **Proration pura e testada** (`app/pricing.py`): crédito do plano antigo e
  débito do novo sobre a fração restante do período, em segundos exatos.
  Upgrade gera fatura de ajuste aberta; downgrade vira saldo de crédito
  aplicado à próxima fatura.
- **Dunning puro e testado** (`app/dunning.py`): delays de retry
  `[1, 3, 5, 7, 10]` dias, esgotamento da agenda e regra de grace period.
- **State machines explícitas**: subscription
  (`trialing → active ⇄ past_due`, `paused` reservado, `canceled`) e invoice
  (`open → paid | overdue → uncollectible`, `void` reservado), validadas no
  serviço — fatura paga recusa novas tentativas (409).
- **Âncora de recorrência mensal** (`Subscription.billing_anchor_day`):
  o dia original de início da assinatura é persistido e todo avanço de
  período é calculado a partir dele, nunca do fim do período anterior.
  Assinatura iniciada em 31/01 fatura 28/02 (29/02 em ano bissexto),
  volta para 31/03, 30/04, 31/05 — sem deriva acumulada para o dia 28.
  Política para início no último dia do mês: a âncora é o dia literal,
  não "fim do mês" — quem assina em 28/02 fatura dia 28 em março; quem
  assina em 29/02 fatura dia 29, limitando a 28/02 em anos não
  bissextos e voltando a 29 em março. Só âncoras 29–31 sofrem clamp,
  e só no mês em que o dia não existe. A migration
  `c4f1a2b3d5e6` faz backfill pelo dia da fatura mais antiga da
  assinatura (ou de `current_period_start` se não houver fatura).
- **Billing cycle** (`services.run_billing_cycle`): avança períodos vencidos
  gerando faturas, marca `open` vencidas como `overdue`, aplica
  `cancel_at_period_end` e cancela subscription `past_due` além da graça
  (14 dias, configurável), marcando suas faturas `uncollectible`.
- **Auth por API key**: chave em texto claro retornada uma única vez na
  criação do customer; só o SHA-256 é persistido. Tudo escopado por
  customer (isolamento entre tenants verificado em teste).
- **Migrations Alembic** com upgrade/downgrade testados, testes de unidade
  (pricing/dunning), API (TestClient + SQLite) e de serviço (constraint +
  idempotência).

## Como rodar

### Local (SQLite)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
alembic upgrade head
uvicorn app.main:app --reload   # http://localhost:8000/docs
```

### Docker Compose (PostgreSQL)

```bash
docker compose up --build       # API em http://localhost:8004/docs
```

### Testes

```bash
pytest -q
ruff check app tests scripts
```

## Fluxo rápido (curl)

```bash
# 1) Bootstrap (demo): cria customer e devolve a API key uma vez
curl -s -X POST localhost:8000/customers \
  -H 'Content-Type: application/json' \
  -d '{"email":"demo@example.com","name":"Demo"}'
# guarde api_key; use como header X-API-Key nas chamadas abaixo

# 2) Planos
curl -s -X POST localhost:8000/plans -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"code":"basic","name":"Basic","price_cents":3000,"interval_months":1,"tax_rate_bps":0}'

# 3) Assinatura (start_at e trial_days opcionais)
curl -s -X POST localhost:8000/subscriptions -H "X-API-Key: $KEY" \
  -H 'Content-Type: application/json' -d '{"plan_id":"<plan_id>","trial_days":14}'

# 4) Gerar fatura do período (idempotente)
curl -s -X POST "localhost:8000/subscriptions/<sub_id>/invoices/generate?period_start=2026-01-01T00:00:00Z" \
  -H "X-API-Key: $KEY"

# 5) Pagamento simulado (sucesso ou falha) e ciclo de billing
curl -s -X POST localhost:8000/invoices/<invoice_id>/payment-attempts \
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{"success":true}'
curl -s -X POST localhost:8000/billing/run -H "X-API-Key: $KEY"
curl -s localhost:8000/metrics -H "X-API-Key: $KEY"
```

Scripts úteis: `python -m scripts.seed` (customer + planos + assinatura de
demo) e `python -m scripts.run_billing_cycle [email]` (ciclo para um
customer ou todos).

## Limitações honestas

- **Pagamentos são simulados**: nenhum gateway real é chamado. O campo
  `success` do payload decide o desfecho — serve para demonstrar dunning e
  transições, não é cobrança.
- **Bootstrap aberto**: `POST /customers` não exige auth (necessário para
  existir um primeiro customer). Em produção precisaria de provisioning
  administrativo; aqui é demo proposital e documentada.
- **Uma subscription não-cancelada por customer**: regra aplicada na camada
  de serviço (índice único parcial não é portável SQLite/PostgreSQL).
  Sob concorrência extrema pode haver corrida entre duas criações
  simultâneas — o esperado seria `SELECT ... FOR UPDATE` ou advisory lock.
- **Trial**: `trial_end` é registrado e o pagamento da primeira fatura
  converte `trialing → active`; não há job dedicado de expiração de trial
  sem fatura — o ciclo de billing avança o período normalmente.
- **`paused` e `void` existem no modelo, sem endpoint**: reservados para
  evolução (pausa de assinatura e anulação de fatura), não implementados.
- **Sem multi-moeda, sem cupons/descontos, sem relatórios fiscais**: preço
  em centavos de uma única moeda implícita; imposto é uma alíquota bps por
  plano.
- **MRR** é aproximado: `price_cents // interval_months` por assinatura
  ativa/past_due, sem normalização de meses de 28–31 dias.
- **Fuso**: datetimes exigem offset; o tipo `UTCDateTime` normaliza para
  UTC (SQLite perde tzinfo no disco e o tipo reanexa UTC na leitura).

## Estrutura

```
app/
  models.py     # SQLAlchemy models + enums de status
  pricing.py    # add_months, compute_tax, prorate (puros)
  dunning.py    # agenda de retries + grace period (puros)
  services.py   # regras de negócio e billing cycle
  security.py   # geração/hash de API key
  schemas.py    # Pydantic v2 (validação)
  api.py        # rotas FastAPI, auth X-API-Key, paginação
  db.py         # engine/session + UTCDateTime
tests/          # pricing, dunning, API, billing cycle, concorrência
migrations/     # Alembic (initial schema)
scripts/        # seed e run_billing_cycle (CLI)
```
