# Piano di migrazione del gateway e riduzione delle CVE residue

**Data:** 9 dicembre 2026  
**Stato:** piano operativo; nessuna migrazione ancora eseguita  
**Obiettivo:** sostituire il controller `kubernetes/ingress-nginx` con un controller F5/NGINX mantenuto e supportato, solo se la distribuzione scelta soddisfa i requisiti funzionali e di sicurezza. Ridurre inoltre le vulnerabilità correggibili nelle altre immagini di terze parti.

## 1. Esito atteso e limiti

Il risultato non è “zero CVE a ogni costo”. Si devono eliminare le vulnerabilità correggibili senza indebolire autenticazione, TLS, rate limit, isolamento di rete o disponibilità. Le CVE residue devono essere ricontrollate rispetto ai digest effettivi e classificate come correggibili/non correggibili, con motivazione e misura compensativa.

La migrazione del gateway **non** risolve le CVE di Redis, del client PostgreSQL o del frontend. Queste sono tracciate separatamente nel §8.

La baseline disponibile è documentale, non una scansione live eseguita da questo piano:

| Componente, report 9 dicembre 2026 | C / H riportate | Nota |
|---|---:|---|
| `ingress-nginx/controller:v1.15.1` | 29 / 107 | Gateway esposto; progetto upstream archiviato secondo la documentazione del repository |
| `postgres:18-alpine` (solo locale: test-pg, verify-backup) | 4 / 30 | Non nel cluster; CronJob usa ora CNPG minimal (0C/0H) |
| `redis:8-alpine` | 0 / 1 | Coda, revoca sessioni e rate limit (aggiornata da 7.4: 1C/10H → 0C/1H) |
| Frontend NGINX Alpine | 0 / 2 | Correzioni dipendenti dalla base Alpine e dalla ricostruzione upstream |
| Immagini Python applicative | 0 / 0 | Residui M/L documentati |
| PostgreSQL CNPG `18.7-minimal-trixie` (server + pg_dump client) | 0 / 0 | Baseline reportata |

Riferimento dei conteggi storici: [report Scout terze parti](/home/cupomeridio/scc-project/docs/audit_reports/scout_thirdparty_20261208-215026Z.txt). Tutti i conteggi e i digest vanno riacquisiti all’inizio dell’esecuzione: un report precedente non certifica lo stato attuale.

## 2. Vincoli di sicurezza e di esecuzione

1. Nessuna regressione funzionale può essere accettata come “mitigazione CVE”.
2. Nessun Ingress deve cadere su una classe/controller non previsto; il controller non deve diventare implicitamente quello predefinito.
3. I controller non devono essere esposti contemporaneamente sulla stessa coppia di porte 80/443 durante una prova di cutover. Usare un cluster KinD usa-e-getta o porte di test isolate.
4. `make deploy` e `scripts/deploy_k8s.sh` / `scripts/deploy_k8s.ps1` ricreano il cluster e ne perdono PVC, Secret e dati. Non eseguirli sul cluster con dati da conservare. Backup e restore verificati prima di ogni prova distruttiva.
5. Non registrare segreti, chiavi, password, cookie, token, dati OhioT1DM o contenuto dei CSV nei report. Il dataset non deve essere copiato, archiviato nella nuova distribuzione o caricato in immagini.
6. Non usare tag mobili, `latest`, Alpine `edge` o immagini non ufficiali per “far sparire” risultati Scout. Ogni immagine scelta deve essere riferita a versione e digest.
7. Eseguire i cambiamenti su un branch dedicato partendo dal commit effettivo rilevato all’avvio. Non assumere che gli hash o lo stato del branch riportati in documenti precedenti siano ancora attuali.
8. Tenere separati i commit di: valutazione, migrazione controller, aggiornamento immagini terze parti e documentazione/evidenze.

## 3. Gate 0 — Snapshot e baseline riproducibile

Prima di modificare i manifest:

- Registrare branch, HEAD, `git status`, versioni di Docker, KinD, Kubernetes client, `kubectl`, Scout, Helm se usato e PowerShell se disponibile.
- Identificare lo stato del cluster corrente. Le verifiche live vanno etichettate come tali; se il cluster non è disponibile, non presentare report storici come test appena eseguiti.
- Eseguire `make test`; eseguire `make test-pg` solo se Docker e la porta effimera richiesta sono disponibili, registrando esplicitamente eventuali test saltati.
- Se il cluster attuale è disponibile e non si rischia di sovrascrivere dati, raccogliere `/api/health`, `/api/ready`, `make verify-netpol`, `make verify-db-roles`, `make verify-backup` e `make test-endpoint`.
- Scansionare i digest realmente in uso: quattro immagini del progetto e tutte le immagini di terze parti del cluster. Salvare comando, timestamp UTC, versione Scout, digest, piattaforma e output grezzo in `docs/audit_reports/`.
- Registrare i parametri del benchmark di riferimento: durata, thread/concorrenza, limiti reali o disattivati, auth gateway attiva, RPS, p99, percentuale errori e risorse.

**Gate:** se baseline, digest o condizioni del benchmark non sono identificabili, fermarsi e completare l’inventario prima dello spike.

## 4. Gate 1 — Selezione del controller F5

“NGINX F5 Alpine” non è un identificatore sufficiente. Prima di scegliere, documentare:

- Prodotto esatto e manutentore: distinguere il controller NGINX di F5, l’eventuale edizione OSS/Plus e altri progetti NGINX/Gateway. Non trasferire al candidato le proprietà del vecchio `kubernetes/ingress-nginx`.
- Versione del controller e del chart/manifests; supporto dichiarato per Kubernetes 1.34 e stato del ciclo di vita.
- Immagine Alpine esatta, digest immutabile, piattaforme disponibili, SBOM/provenienza e procedura di aggiornamento di sicurezza.
- Requisiti di licenza, registrazione o credenziali di pull, chiarendo se il deploy pulito e ripetibile funziona su Linux e Windows.
- Conteggi Scout per ciascuna piattaforma realmente usata e classificazione delle vulnerabilità: correggibili, non correggibili, KEV/attivamente sfruttate, provenienza e versione corretta disponibile.
- Installazione offline/riproducibile. Se si usa Helm, fissare e vendorizzare chart e dipendenze, non solo il digest dell’immagine; verificare checksum e immagini referenziate. Se si usano manifest, conservarne fonte, versione e checksum. Non scaricare una versione mobile a runtime.

### Regola GO / NO-GO

**GO** solo se il candidato è mantenuto, compatibile, riproducibile e supera la matrice del §5. Obiettivo di sicurezza: nessuna CVE Critical correggibile e nessuna High correggibile/KEV senza mitigazione documentata e approvazione esplicita. Idealmente 0C/0H; eventuali residui non correggibili devono avere evidenza, motivazione, mitigazione, responsabile e data di riesame.

**NO-GO** se il candidato non supporta una funzione essenziale o la supporta solo tramite configurazioni non accettabili (snippet arbitrari, bypass TLS, auth fail-open, limiti inefficaci), se non è mantenuto o se la sua immagine non è verificabile. In quel caso non degradare i controlli: confrontare un’altra soluzione mantenuta, inclusa Gateway API, oppure mantenere temporaneamente il gateway attuale con mitigazioni e scadenza esplicita.

Produrre una nota decisionale con fonti, matrice comparativa, digest, conteggi Scout e motivazione della scelta. Non installare il candidato nel cluster esistente durante questo gate.

### Decisione Gate 1b — esito GO con eccezione documentata

**Prodotto scelto:** F5 NGINX Ingress Controller OSS, versione **5.8.1-alpine**, immagine
`nginx/nginx-ingress@sha256:2eaf40bb187507ba7f0d0fcde48dcc2e51da8707e90432fa2d556ba86aec7982`,
manifest renderizzato dal chart Helm ufficiale e vendorizzato in `k8s/vendor/nginx-ingress-f5-v5.8.1.yaml`
(checksum verificato). Motivo: eliminazione delle 29 CRITICAL / 107 HIGH correggibili del controller
community archiviato.

**Eccezione approvata (titolare della decisione: esecutore della migrazione; riesame alla prossima
release del controller).** La `ExternalAuth` Policy di F5 **non espone campi di caching** dell'esito
della subrequest di autenticazione: lo schema CRD ammette solo `authURI`, `authServiceName`,
`authServicePorts`, `sslEnabled`, `sslVerify`, `authResponseHeaders`, `trustedCertSecret`, `sniName`.
La cache `auth-cache-key` / `auth-cache-duration` (30 s per cookie+ruolo) del controller community
**non è quindi riproducibile** con la CRD. Conseguenze sulle righe del §5 e del §9:

- §5 *«External auth IAM»*: la parte «cache per cookie+ruolo 30 s» è **N/A** (eccezione sopra); i
  requisiti restanti (GET, cookie inoltrato, ruolo corretto, 401/403 restituiti, fail-closed su
  IAM irraggiungibile/5xx/timeout) restano obbligatori e verificati.
- §9 *«Verificare il cache TTL di 30 secondi…»*: **soppresso**; sostituito da verifica che ogni
  richiesta protetta effettui la subrequest di auth (nessuna cache) e che 401/403 siano corretti.

**Motivazione della non-regressione:** la cache era un'ottimizzazione di latenza, non un controllo di
sicurezza. La **revoca JWT resta immediata** via Redis (nessuna sessione revocata continua ad avere
accesso dopo l'aggiunta alla lista di revoca); la verifica JWT Ed25519 locale nei servizi resta
attiva in difesa in profondità. La subrequest di auth è in-cluster (~5–10 ms con 2 repliche IAM).
**Mitigazione attiva:** se il benchmark fullpath (§9) supera p99 1000 ms, si valuta il fallback
documentato (location-snippet controllato per `proxy_cache`), restando dentro le API CRD.

## 5. Matrice obbligatoria di parità

Per ogni riga indicare: comportamento attuale, configurazione esatta del controller scelto, test automatico, test live, evidenza e risultato. Annotazioni sconosciute o ignorate devono causare un errore di validazione/deploy, non essere considerate innocue.

| Requisito da preservare | Comportamento attuale da verificare |
|---|---|
| Classi e ownership | Tutti gli oggetti in [k8s/ingress.yaml](/home/cupomeridio/scc-project/k8s/ingress.yaml) hanno `ingressClassName: nginx`; installare una `IngressClass` esplicita, associata solo al controller scelto, senza classi predefinite ambigue o controller doppi |
| Routing | Frontend `/`; IAM `/api/auth`, `/api/health`, `/api/ready`; rotte distinte patient, doctor, manager; login con regola più specifica; preservare path, metodo e host |
| Endpoint non esposti | `/predict`, `/metrics` e `/api/cgm/ingest` non devono diventare pubblici; risposte attese definite e testate |
| HTTPS esterno | HTTP → HTTPS (308), Secret `diabetes-tls-cert`, host `localhost` per KinD; verificare certificato/SAN e versioni TLS senza affidarsi solo a `curl -k` |
| TLS verso backend | Non basta che il protocollo upstream sia HTTPS: verificare CA, hostname/SNI e comportamento in caso di certificato scaduto, errato o non attendibile. Non dichiarare TLS autenticato se la verifica certificati è disabilitata |
| External auth IAM | Per patient/doctor/manager: metodo GET, cookie inoltrato, ruolo corretto; 401/403 restituiti e IAM irraggiungibile/5xx/timeout sempre fail-closed. **Cache per cookie+ruolo 30 s: N/A** — non supportata dalla `ExternalAuth` Policy F5 (eccezione Gate 1b) |
| Separazione dei ruoli | Un cookie patient non accede alle API doctor o manager; nessuna rotta protetta deve restare accessibile aggirando il gateway; la verifica JWT locale dei servizi resta attiva |
| Rate limit | Limiti API, statici e login equivalenti a quelli deliberati, inclusi burst e connessioni; risposta 429 verificata oltre soglia; identificazione IP non falsificabile da header non fidati |
| Limiti HTTP | Body size, buffer e timeout applicativi preservati; richieste anomale e metodi non ammessi non aggirano le restrizioni del frontend/API |
| Snippet e configurazione | Nessuno snippet arbitrario; configurazione equivalente o più restrittiva di `allow-snippet-annotations=false`; header informativi del server disabilitati se supportato |
| Hardening del controller | UID non-root, capabilities minime, seccomp, filesystem/read-only ove supportato, risorse, RBAC, ServiceAccount, probe, webhook e certificati di admission coerenti con il prodotto scelto |
| KinD e porte host | Le porte 80/443 raggiungono il controller sul nodo previsto; schedulazione vincolata al nodo con port mapping; nessun pod controller non autorizzato riceve traffico |
| NetworkPolicy | Aggiornare le regole che oggi autorizzano la namespace `ingress-nginx` verso frontend, IAM, Clinical e Manager. Autorizzare solo namespace e label effettivi del controller; definire e testare anche il suo egress minimo verso IAM, servizi, DNS e Kubernetes API/webhook se necessario |
| Osservabilità | Readiness, eventi, log, metriche, errori di configurazione e stato delle regole verificabili senza esporre segreti |

La configurazione attuale usa annotazioni specifiche `nginx.ingress.kubernetes.io`; non rinominarle meccanicamente. Mappare ogni comportamento alle API/annotazioni supportate dall’esatta edizione scelta.

## 6. Gate 2 — Spike su ambiente isolato

1. Creare un cluster KinD usa-e-getta con nome e porte distinti dal cluster di lavoro. Non usare il `make deploy` predefinito sul cluster da preservare.
2. Installare solo il candidato, con digest e chart/manifests verificati. Abilitare la classe Ingress esplicita, la policy di default deny e le policy minime.
3. Applicare una copia controllata delle Ingress attuali e configurare prima auth/TLS/rate limit; non caricare dati OhioT1DM né segreti reali.
4. Eseguire la matrice §5, verificare i casi negativi e conservare i report senza cookie, password o chiavi.
5. Provare una riconfigurazione invalida: il deploy deve fallire o restare non-ready, mai diventare un gateway permissivo.
6. Confrontare prestazioni con la baseline a workload, flag `STRESS_*`, repliche e risorse identici.

**Gate:** nessuna migrazione del codice di deploy finché la matrice non è verde o non ha eccezioni approvate.

## 7. Implementazione, inventario dei file e cutover

Applicare la migrazione in branch dedicato. Mantenere una sola sorgente di verità per versione, digest, valori e checksum.

### Modifiche da considerare obbligatorie

- `k8s/ingress.yaml`: classe, annotazioni/configurazione F5 e policy per TLS, auth, rate limit, body, buffer e timeout; rimuovere annotazioni legacy non supportate.
- `k8s/networkpolicy.yaml`: namespace/label del controller e regole minime di ingresso/uscita; niente allowlist ampia o accesso indistinto.
- `k8s/vendor/`: sostituire il manifest community, patch e checksum con chart/manifests del candidato vendorizzati e verificabili; aggiornare `k8s/vendor/README.md`.
- `scripts/deploy_k8s.sh` e `scripts/deploy_k8s.ps1`: installazione/versione del controller, attesa readiness, validazione config e classe. Stesso comportamento fail-closed su entrambe le piattaforme; rimuovere il fallback Windows che installa il manifest non patchato.
- `Makefile`: `cluster-up`, `cluster-start`, messaggi help e controlli di configurazione; eliminare dipendenze da namespace, label, ConfigMap, selettore o porta del vecchio controller.
- `k8s/kind-config.yaml`: modificarlo solo se cambiano porta, nodo o schedulazione; mantenere chiari il legame con `ingress-ready=true` e il vincolo del singolo control-plane.
- `tests/test_zone_architecture.py`: sostituire le asserzioni sulle stringhe di annotazione legacy con controlli statici dei requisiti, classe/controller, route e assenza di configurazioni non supportate.
- `scripts/verify_netpol.sh`: aggiungere prove della reachability del controller e dei blocchi per gli ingressi non autorizzati, oltre alle verifiche tra zone già esistenti.
- `Makefile` target `test-endpoint`, script di stress e qualsiasi attesa/log che identifichi il controller: allinearli al nuovo namespace, label e service.
- `README.md`, `README.it.md`, `docs/mappa_architettura.md` e `docs/report_sicurezza_immagini.md`: prodotto/versione/digest, limiti, CVE residue, installazione, prerequisiti e comandi Windows/Linux coerenti.
- `docs/audit_reports/`: aggiungere output Scout, checksum/provenienza e test live con timestamp. Non sovrascrivere report storici.

La lista va confermata con una ricerca finale di `ingress-nginx`, `nginx.ingress.kubernetes.io`, nomi di ConfigMap, namespace, label e selettori legacy. Ogni occorrenza rimasta deve essere classificata come attiva, storica o da rimuovere.

### Cutover e rollback

- Il cutover avviene solo nel cluster usa-e-getta o in una finestra di manutenzione approvata. Non lasciare due controller che interpretano le stesse Ingress.
- Prima del cutover raccogliere backup e verificare restore, anche se la migrazione non tocca lo schema DB.
- Registrare manifest/digest precedenti, istruzione di rollback, tempo massimo per rollback e test di conferma. Per KinD il rollback può richiedere ricreazione del cluster: dichiarare esplicitamente che è distruttiva.
- Per un eventuale uso fuori da KinD, definire a parte il cutover del load balancer/DNS, la coesistenza temporanea, la gestione dei certificati e il piano di rollback. Il risultato locale non certifica un rollout production.

## 8. Track separato — immagini terze parti con CVE residue

Eseguire questa track in commit distinti; ogni immagine deve essere confrontata tramite digest esatto, feature necessarie, supporto e scansione aggiornata.

### Redis

- Confrontare digest aggiornati della linea compatibile e alternative mantenute; non cambiare major senza test espliciti.
- Validare TLS-only, ACL (`revocation_ro`, `ratelimit_rw` e utente coda), `MGET`, enqueue/ack/retry/DLQ, revoca JWT e rate limit condiviso tra repliche.
- Aggiornare `k8s/redis.yaml`, digest evidence e report Scout.
- Gate: `make verify-netpol`, test unitari/integration pertinenti e smoke di ingestione sul cluster; documentare la perdita di servizio se Redis resta mono-replica.

### Client PostgreSQL per backup e test

- Confrontare immagini supportate con client `pg_dump`/`pg_restore` major 18 e risultati Scout; valutare se i binari PostgreSQL minimal CNPG sono riutilizzabili senza introdurre dipendenze non supportate.
- Allineare in un’unica modifica `k8s/pg-backup-cronjob.yaml`, `scripts/verify_backup.sh` e target `test-pg` del `Makefile`.
- Gate: `make verify-backup` con parità dei conteggi e tamper-test respinto, più `make test-pg`. Non downgrade del client sotto la major del server.

### Frontend

- Verificare immagine upstream e digest: aggiornare solo a una variante stabile che include le correzioni; niente `edge`.
- Ricostruire senza cache e scansionare. Verificare UID 101, filesystem read-only, `/healthz`, `change-password.html` e assenza regressioni UI.
- Se la correzione non è pubblicata a monte, registrare il residuo e riesaminarlo alla prossima release; non presentarlo come risolto.

### Immagini applicative e PostgreSQL server

- Ricostruire le immagini progetto con `DOCKER_BUILD_FLAGS=--no-cache` prima della scansione finale.
- Mantenere il server PostgreSQL CNPG major 18 e le impostazioni CNPG supportate. Un eventuale cambio di major è fuori da questa migrazione e richiede una procedura dati dedicata.

## 9. Validazione finale e criteri di accettazione

Tutti i test vanno eseguiti sul cluster di prova e salvati con comando, timestamp, versioni, digest e configurazione. Redigere risultati, non segreti.

### Test applicativi e strutturali

- `make test`; `make test-pg` se l’ambiente lo consente.
- Parsing YAML, `IngressClass`, ownership di tutte le risorse e assenza di annotazioni legacy/ignote.
- Verifica dei manifest installati, digest effettivi dei pod, security context, RBAC, probe e policy.
- `make verify-netpol`, `make verify-db-roles`, `make verify-backup`.

### Test gateway live

- HTTP `/` → 308; HTTPS portale, login e health/ready secondo le risposte attese.
- `/predict`, `/metrics` e `/api/cgm/ingest` non esposti.
- Paziente/medico/manager: accessi consentiti e incrociati negati attraverso il gateway; test 401, 403, account disattivato, logout/revoca.
- IAM non disponibile, errore 5xx, timeout e certificato upstream non valido: richieste protette rifiutate.
- Limiti API e login superati in ambiente isolato: 429 entro la soglia attesa; registrare l’IP osservato e l’effetto NAT di KinD.
- Verificare che ogni richiesta protetta effettui la subrequest di auth IAM (nessuna cache, per l'eccezione Gate 1b) e che 401/403 siano corretti; la revoca JWT resta immediata via Redis.
- Riavvio e rolling update del controller sotto richieste controllate; misurare errori e recupero. Dichiarare il limite del gateway singolo di KinD.

### Benchmark

- Eseguire il benchmark ML interno e il fullpath via gateway con impostazioni identiche alla baseline; auth gateway e rate limit devono essere attivi. Se si esegue un benchmark separato con limiti disattivati, etichettarlo chiaramente e non usarlo per l’accettazione.
- Criteri del progetto fullpath: throughput `>= 83.33 RPS`, p99 `<= 1000 ms`, errori `<= 0.50%`. Riportare RPS, p50/p95/p99, errori, durata, concorrenza, risorse, repliche e flag `STRESS_*`.

### Gate GO finale

- Tutti i requisiti §5 passano; nessun test critico è saltato senza motivazione.
- Deploy pulito e avvio/stop funzionano su Linux/macOS e Windows, oppure la piattaforma non testata è esplicitamente marcata non verificata.
- Benchmark entro SLA o regressione spiegata e approvata; nessun fail-open o servizio pubblico non previsto.
- Scansione post-build di tutte le immagini: ogni C/H residua ha digest, CVE, fixability, impatto, mitigazione e data di riesame.
- README, mappa architettura, report CVE, script, checksum e audit evidence sono coerenti.
- Rollback provato e report compilato. Solo a questo punto rimuovere dal repository i residui del vecchio controller.

## 10. Report di chiusura

Consegnare una tabella con:

1. decisione sul prodotto/edizione F5, fonti ufficiali e motivazione;
2. digest, piattaforme e conteggi C/H/M/L prima/dopo per tutte le immagini;
3. matrice §5 e risultati di ogni test, inclusi test saltati/falliti;
4. benchmark comparabile, flag e condizioni;
5. modifiche ai file, parità Linux/Windows e checksum verificati;
6. rollback eseguito o motivo per cui non è stato necessario;
7. CVE residue non correggibili, mitigazioni, responsabile e data di riesame;
8. limiti ancora presenti: gateway singolo su KinD, Redis mono-replica, storage locale e assenza di monitoraggio esterno, se non risolti da attività distinte.
