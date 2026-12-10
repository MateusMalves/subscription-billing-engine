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
- **Dunning com executor** (`app/dunning.py` + `dispatch_due_retries`):
  delays de retry `[1, 3, 5, 7, 10]` dias separados da execução. O
  dispatcher só cobra retry vencido (`next_retry_at <= now`, nunca
  antes), para no esgotamento da agenda e registra cada resultado.
  O claim é uma linha `pending` em `payment_attempts` protegida por
  índice único parcial (uma pendente por fatura): dois dispatchers
  concorrentes não cobram o mesmo retry, e claim de dispatcher que
  caiu expira (TTL 15 min) e é reaproveitado. Qualquer exceção do
  gateway (não só recusa nem só `GatewayError`) vira tentativa falha
  com `failure_reason` registrado e o próximo backoff; nada fica
  preso em `pending` e uma fatura ruim não para o resto do run. O
  claim persiste uma `idempotency_key` antes da chamada: reclaim de
  claim expirado e retry após erro de desfecho desconhecido
  reutilizam a mesma chave, então cobrança ambígua (gateway cobrou,
  resposta se perdeu) não debita duas vezes num gateway que honra
  idempotency keys — o simulado honra, com ledger por chave
  (`charges` = débitos reais, `requests` = chamadas). Recusa
  definitiva ganha chave nova. Gateway é simulado
  (`app/gateway.py`); endpoint `POST /billing/dunning/run`, CLI
  `python -m scripts.run_dunning` e worker autônomo
  `python -m app.dunning_worker` (loop a cada
  `DUNNING_WORKER_INTERVAL_SECONDS`, padrão 60s, logs JSON, SIGTERM
  encerra após o ciclo atual, erro num ciclo não mata o worker;
  serviço `dunning-worker` no Compose, seguro escalar pelo claim
  atômico).
- **Concorrência no banco, não só no serviço**: índice único parcial
  garante uma subscription não-cancelada por customer (PostgreSQL e
  SQLite; canceladas não contam, dá para reassinar). Troca de plano e
  consumo de saldo de crédito usam lock de linha
  (`SELECT ... FOR UPDATE`, ordem customer → subscription) no
  PostgreSQL e coluna `version` de optimistic locking nos dois
  bancos: mudança concorrente vira 409, e geração simultânea de
  faturas de períodos diferentes disputando o mesmo saldo faz retry
  sobre estado fresco — crédito nunca é aplicado duas vezes nem fica
  negativo. Testes de corrida com sessões independentes em arquivo
  SQLite; variantes PostgreSQL marcadas `postgres` (rodam na CI via
  `DATABASE_URL`, ou localmente com `TEST_DATABASE_URL`).
- **Ciclo de vida da trial**: trial precisa terminar dentro do
  primeiro período. Ao atingir `trial_end`, o billing cycle cria a
  primeira fatura do período inicial com vencimento em `trial_end`;
  a subscription fica `trialing` aguardando o primeiro pagamento
  (sucesso → `active`; falha → `past_due` + dunning). Trial expirada
  sem pagamento além da graça cancela e marca a fatura
  `uncollectible`; `cancel_at_period_end` durante a trial cancela em
  `trial_end` sem fatura. Períodos não avançam enquanto a primeira
  fatura não é paga.
- **Validação de períodos de fatura**: `generate_invoice` só aceita
  o período atual e períodos anteriores alinhados ao ciclo ancorado
  (desde `started_at`, pelo intervalo do plano e
  `billing_anchor_day`) — backfill de período perdido é permitido.
  Período futuro, anterior ao início ou desalinhado é rejeitado
  (400); período já faturado retorna a fatura existente
  (idempotente); subscription cancelada rejeita (409).
- **Fatura coberta por crédito liquida sem gateway**: total zerado
  por saldo de crédito (exato ou maior, resto fica no saldo) nasce
  `paid`, com tentativa de valor 0 e `gateway_ref="credit_balance"`
  registrando a liquidação, sem entrar em dunning nem vencer.
  Crédito parcial cobra só o restante. Vale também para fatura de
  ajuste de troca de plano e para a primeira fatura da trial
  (ativa a assinatura). Faturas zero legadas ainda abertas são
  liquidadas pelo billing cycle.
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
demo), `python -m scripts.run_billing_cycle [email]` (ciclo para um
customer ou todos) e `python -m scripts.run_dunning` (executor de
retries vencidos; `SIMULATED_GATEWAY_SUCCESS=false` simula falha).

## Limitações honestas

- **Pagamentos são simulados**: nenhum gateway real é chamado. O campo
  `success` do payload decide o desfecho — serve para demonstrar dunning e
  transições, não é cobrança.
- **Bootstrap aberto**: `POST /customers` não exige auth (necessário para
  existir um primeiro customer). Em produção precisaria de provisioning
  administrativo; aqui é demo proposital e documentada.
- **Validação de período usa o intervalo do plano atual**: período
  histórico gerado sob outro intervalo já existe como fatura e é
  retornado; um período antigo não faturado de um intervalo anterior
  pode ser rejeitado como desalinhado.
- **Tentativa manual de pagamento** (`POST .../payment-attempts`)
  continua sendo override do operador com resultado simulado; quem
  respeita `next_retry_at` é o dispatcher de dunning.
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
  gateway.py    # gateway simulado idempotente do dispatcher
  dunning_worker.py # worker autônomo do dispatcher (loop + SIGTERM)
  services.py   # regras de negócio e billing cycle
  security.py   # geração/hash de API key
  schemas.py    # Pydantic v2 (validação)
  api.py        # rotas FastAPI, auth X-API-Key, paginação
  db.py         # engine/session + UTCDateTime
tests/          # pricing, dunning, API, billing cycle, concorrência
migrations/     # Alembic (initial schema)
scripts/        # seed e run_billing_cycle (CLI)
```
