# AppSpesa Feed Builder

Genera un catalogo prezzi normalizzato (`schemaVersion: 2`) da supermercati e discount italiani:
- **e-commerce** (8 connettori): Conad, Esselunga, Tigros, Carrefour, Coop, Bennet, CosìComodo, Pam a Casa
- **volantini digitali / vetrine promozionali** (`flyers/`): Lidl, Eurospin, PENNY, iN's Mercato, MD, ALDI

Ogni offerta è un `CatalogOfferItem` con `cap`, `category`, `subcategory`, `price`, `originalPrice`, `isPromo`, `imageUrl`, `unitPriceLabel`, `quantityLabel`; i prodotti da volantino hanno `channelType="flyer_only"`, `supportsOnlineCart=false` e `validUntil` (ISO `YYYY-MM-DD`) quando disponibile.

## Feed pubblicato

- **Feed Gzip (canonico)**:
  `https://raw.githubusercontent.com/BaldTambo93/appspesa-feed/feed-data/output/price_feed.json.gz`
- **Metadati/versione**:
  `https://raw.githubusercontent.com/BaldTambo93/appspesa-feed/feed-data/feed_info.json`

Il feed viene pubblicato sul branch `feed-data` con un **unico commit orfano** (force-push): ogni aggiornamento sostituisce il commit precedente, evitando di far crescere il repository con un binario da ~8 MB a ogni run. Il branch `main` contiene il codice sorgente.

## Comandi principali

```powershell
# Estrazione completa (e-commerce + volantini) con checkpoint e output JSON/Gzip
python main.py

# Solo volantini digitali (senza browser e-commerce), es. per un CAP
python main.py --flyers-only --cap 21021

# Ricrea il feed unendo i checkpoint esistenti (senza avviare il browser)
python main.py --merge-only

# Pubblica su GitHub (validazione + branch feed-data)
python main.py --merge-only --publish

# Estrazione completa + pubblicazione (o doppio clic su aggiorna_e_pubblica.bat)
python main.py --mode full_catalog --publish
```

## Configurazione (`config.json`)

- `mode`: `full_catalog` (default) o `queries_only`
- `caps`: lista CAP (Multi-CAP)
- `enabled_connectors`: catene e-commerce
- `skip_connectors`: catene e-commerce temporaneamente saltate (default `["esselunga"]` finché il sito non è raggiungibile); i loro checkpoint esistenti restano comunque nel feed
- `enabled_flyers`: estrattori volantini (`lidl`, `eurospin`, `penny`, `ins`, `md`, `aldi`)
- `manual_fallback`: `false` per run non presidiati
- `checkpoints_dir`, `output_file`, `output_gz_file`
- Pubblicazione: `publish_branch` (default `feed-data`), `publish_min_items`, `publish_max_drop_percent`, `publish_allow_shrink`

## Validazione pre-pubblicazione

Prima di pubblicare viene controllato automaticamente che:
- `schemaVersion == 2`, `totalItems` coerente e sopra `publish_min_items`
- nessun `id` duplicato/vuoto, campi obbligatori e `price` validi, `channelType`/`supportsOnlineCart` coerenti, `validUntil` ISO valida
- il file Gzip esista e sia un gzip valido
- il feed non cali oltre `publish_max_drop_percent` rispetto all'ultima versione pubblicata (salvo `publish_allow_shrink: true`)

In caso di errore la pubblicazione viene annullata (exit code 3) ma i file locali restano salvati.

## Test automatici

```powershell
python -m unittest discover -s tests -t . -v
```

I test coprono il modello `CatalogOfferItem`, i parser/helper dei volantini e la validazione pre-pubblicazione. La GitHub Action `.github/workflows/tests.yml` li esegue a ogni push su `main`.

## Monitoraggio feed

```powershell
python controlla_feed.py
```

Controlla schema, duplicati, presenza prodotti per catena, freschezza (`max-age-days`) e stampa `ESITO: OK` oppure exit code 1 con l'elenco anomalie.

## Aggiornamento automatico volantini

- `aggiorna_volantini_e_pubblica.bat`: aggiorna solo i volantini, poi `--merge-only --publish` (nessun browser e-commerce); log in `output/scheduled_flyers.log`.
- `installa_schedulazione_volantini.ps1`: registra l'attività pianificata Windows (lunedì e giovedì alle 09:00, solo a utente connesso).
- `rimuovi_schedulazione_volantini.ps1`: rimuove l'attività pianificata.
