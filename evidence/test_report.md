# Test report

Report dei test a cui rimandano `k8s_sla.tex` (capitolo "Stress test", "Acceptance criteria", "Fault tests") e `k8s_conclusions.tex`.
I documenti LaTeX definiscono cosa si misura e quando un test è superato; questo report riporta i valori misurati.
I report grezzi citati sono in `evidence/audit_reports/`; i numeri importanti sono riportati qui, così il report si legge da solo.

## 1. Ambienti di prova

Stesso portatile, due sistemi in dual boot: 16 CPU logiche, 16 GB di RAM.

| | Windows (ambiente di riferimento) | Debian (ambiente di confronto) |
|---|---|---|
| Sistema | Windows 11 Pro, Docker Desktop 29.10.2 su WSL2 (11 GB assegnati) | Debian 13, Docker Engine |
| Disco | SSD NVMe interno (fdatasync: circa 2.860 operazioni/s, 0,35 ms ciascuna) | disco rigido da 5.400 giri/min in un case USB 3.0 (fdatasync: circa 40 operazioni/s, 24,6 ms ciascuna) |
| Cluster | kind 0.33, 3 nodi (1 control plane, 2 worker), Kubernetes 1.34.11 | uguale |
| Componenti | F5 NGINX Ingress 5.8.1, CloudNativePG 1.30.2 (PostgreSQL 18.7, 2 istanze, replica sincrona) | uguale |

In kind tutti i nodi sono container sullo stesso disco: primario e standby di PostgreSQL, etcd e i log condividono il disco fisico.
Su un disco rigido ogni commit sincrono (scritto sul primario e confermato dallo standby) attende due scritture sullo stesso disco:
per questo le misure di Windows sono quelle di riferimento, e quelle di Debian mostrano quanto conta il disco.

## 2. Verifiche di sicurezza e di funzionamento (Windows, 28/12/2026)

| Verifica | Esito | Report grezzo |
|---|---|---|
| Suite pytest + test su PostgreSQL 18 reale | 118 passati (1 saltato) + 1 passato | |
| Deploy su cluster già creato | riuscito in 137 s | |
| NetworkPolicy (`make verify-netpol`) | applicate correttamente in tutte le zone, nessun permesso o divieto fallito | `netpol_20261228-184519.txt` |
| Ruoli del database e audit log append-only (`make verify-db-roles`) | tutti i controlli superati | `db_roles_20261228-184753Z.txt` |
| Sicurezza del cluster (`make verify-cluster-security`) | tutti i controlli superati | `cluster_security_20261228-184519.txt` |
| Backup cifrato (`make verify-backup`) | chiave privata assente dal cluster; backup manomesso rifiutato (InvalidTag); ripristino con tutte le righe (17 utenti, 13 pazienti, 14.922 letture, 106 pasti, 16 righe di audit) | `backup_restore_20261228-185143Z.txt` |
| Docker Scout, 4 immagini | 0 critiche, 0 alte, 0 medie, 25 basse (nessuna correggibile) | `scout_20261228-184747Z.txt` |
| Riaddestramento (`make retrain`) | challenger 1.0.1 pubblicato, controllo di qualità **non superato**: resta in attesa, il modello in servizio non cambia | `retrain_20261228-184747Z.txt` |

Riaddestramento, valori misurati: champion 1.0.0 RMSE 1,0204 mmol/L; challenger 1.0.1 RMSE 1,0202 mmol/L, MAE 0,7129, accuratezza delle fasce di rischio 72,69 %.
L'intervallo di confidenza bootstrap al 95 % della differenza di RMSE è [-0,0079; 0,0071] mmol/L (n = 4.658): contiene lo zero,
quindi il miglioramento non è dimostrato e il controllo blocca la promozione. È il comportamento previsto (`k8s_model.tex`).

## 3. Stress test (Windows)

### 3.1 Solo servizio di previsione

`make stress-test` (wrk dentro il cluster, 4 thread, 100 connessioni, 30 s):

| Richieste/s | p50 | p99 | Errori |
|---:|---:|---:|---:|
| 1.371,04 | 79,7 ms | 393,2 ms | 0 |

Il modello regge circa 16 volte il carico richiesto sul percorso completo: non è il collo di bottiglia.
Report grezzo: `wrk_20261228-185239Z.txt`.

### 3.2 Percorso completo (criteri di accettazione)

`make stress-test-full`: gateway (TLS, rate limit, verifica dell'identità) → servizio paziente → servizio di previsione → PostgreSQL.
Condizioni: 1.000 pazienti di prova creati e autenticati prima del test, un cookie dopo l'altro (script Lua), limiti per utente e per dispositivo attivi,
limite per indirizzo del gateway alzato (tutte le richieste partono da un solo computer), riscaldamento a 4 gradini, poi 60 s di misura,
simulatore dei sensori a 10.000 trasmissioni/min in parallelo.

| Criterio | Misurato | Obiettivo | Esito |
|---|---|---|---|
| Throughput | 88,19 richieste/s | ≥ 83,33 (5.000/min) | superato |
| Latenza p99 | 73,3 ms (p95 37,5, media 30,7) | ≤ 1.000 ms | superato |
| Tasso di errore | 0,00 % | ≤ 0,5 % | superato |
| Limiti per utente | 0 pasti rifiutati (429) | 0 | superato |
| Previsioni reali | 0 pasti senza letture recenti | 0 | superato |
| Carico dei sensori | 9.996,4/min, errori 0 % | ≥ 95 % di 10.000/min | superato |

Repliche scelte dall'autoscaler durante il test: servizio paziente da 2 a 4 (massimo), servizio di previsione 3 (minimo), IAM 4 (salito per i 1.000 login fatti prima della misura).
Risorse dei nodi alla fine: worker 2,1 e 1,8 CPU, 2,2 e 1,9 GB.
Report grezzo: `wrk_fullpath_20261228-204559Z.txt`.

**Esito: tutti i criteri di accettazione sono rispettati.**

## 4. Test di guasto (Windows)

`make fault-tests`. In ogni caso girano in parallelo: wrk (30 pasti/s), il simulatore dei sensori (1.000 trasmissioni/min) e una sonda che dichiara un pasto ogni 0,5 s con 100 altri pazienti.
Il guasto arriva dopo 15 s, il carico continua per 30 s dopo il ripristino.
"Servizio interrotto" è l'intervallo in cui la sonda non riceve risposte valide.

| Caso | Componente di nuovo attivo (s) | Servizio interrotto (s) | Errori sonda | Errori wrk | Controllo specifico |
|---|---:|---:|---:|---:|---|
| Pod del servizio di previsione | 6,1 | 0,0 | 0/103 | 0 % | |
| Pod del servizio paziente | 6,1 | 0,0 | 0/103 | 0,065 % | |
| Pod dell'IAM | 6,1 | 0,0 | 0/103 | 0,065 % | |
| Primario PostgreSQL (switchover) | 1,5 | 0,5 | 1/116 | 0,76 % | |
| Standby PostgreSQL | 10,9 | 0,0 | 0/120 | 0 % | |
| Identity store | 8,0 | 7,6 | 4/134 | 11,4 % | sessioni revocate prima del guasto ancora rifiutate: superato |
| Coda di ingestione | 7,4 | 0,0 | 0/196 | 0,137 % | nessun paziente con serie incompleta: superato |
| Model repository | 7,3 | 0,0 | 0/105 | 0 % | |
| Nodo worker fermato | 82,5 | 82,4 | 24/357 | 32,0 % | |
| Rolling update del servizio di previsione (stessa versione) | 17,8 | 0,0 | 0/132 | 0,051 % | |

- Interruzione massima 82,4 s (SLA: al massimo 30 minuti); media sui 10 casi 9,1 s (SLA: 3 minuti). **Superato.**
- Mean-time to switchover di PostgreSQL: 1,5 s per la promozione dello standby, 0,5 s di servizio interrotto.
- Identity store: le richieste sono rifiutate (503) finché non riparte, come previsto dal blocco in sicurezza.
- Coda: 33 trasmissioni su 1.620 hanno avuto 503 durante il riavvio; il dispositivo le reinvia con la trasmissione successiva (ogni trasmissione porta l'ultima ora di letture) e alla fine nessuna serie è incompleta.
- Il caso della coda è stato eseguito con 1.000 pazienti, gli altri con 500 a parità di carico, per ridurre i tempi.

Report grezzi: `fault_tests_20261228-210401Z` (coda), `-211403Z` (nodo, identity store), `-212149Z` (PostgreSQL), `-212919Z` (pod di previsione e paziente), `-213653Z` (IAM, model repository), `-214139Z` (rolling update).

### 4.1 Come leggere gli errori di wrk

Gli errori di wrk contano le risposte diverse da 2xx, le connessioni rifiutate e i timeout.
Non contano le connessioni chiuse dal gateway: F5 NGINX Ingress con NGINX open source ricarica la configurazione ogni volta che cambia un pod dietro di lui;
la ricarica completa le richieste in corso e poi chiude le connessioni keepalive inattive, e wrk invia la richiesta successiva su una connessione nuova.
Prova (Debian, 28/12): senza guasti, nessuna ricarica e 0 chiusure; cancellando un pod del servizio di previsione, che non è dietro al gateway, nessuna ricarica e 0 chiusure;
cancellando un pod del servizio paziente o dell'IAM, 2-4 ricariche e circa 130 chiusure (60 connessioni di wrk per ricarica), con la sonda a 0 errori e tutte le risposte con una previsione.
I report riportano le chiusure in una colonna separata. NGINX Plus aggiorna gli upstream senza ricaricare.

## 5. Confronto con Debian (disco rigido)

Serie completa ripetuta su Debian il 29/12/2026 con lo stesso codice (`make deploy`, verifiche, `make stress-test`, `make stress-test-full`, `make fault-tests`).

### 5.1 Verifiche

Deploy riuscito (21 minuti, contro 137 s su Windows: la ricostruzione delle immagini è lenta sul disco rigido).
NetworkPolicy, ruoli del database, sicurezza del cluster e backup cifrato: tutte superate, come su Windows
(backup ripristinato con tutte le righe: 1.019 utenti, 1.014 pazienti, 87.014 letture, 134.549 pasti, 166.860 righe di audit).
Report grezzi: `netpol_20261229-022010.txt`, `db_roles_20261229-022259Z.txt`, `cluster_security_20261229-022315.txt`, `backup_restore_20261229-022328Z.txt`.

### 5.2 Stress test

| Prova | Windows (SSD) | Debian (disco rigido) | Obiettivo |
|---|---:|---:|---|
| Solo servizio di previsione | 1.371 richieste/s, p99 393 ms (30 s) | 1.592 richieste/s, p99 111 ms (60 s) | |
| Percorso completo: throughput | 88,19 richieste/s | 87,78 richieste/s | ≥ 83,33 |
| Percorso completo: p99 / p95 / media | 73,3 / 37,5 / 30,7 ms | **1.375,6** / 827,2 / 283,0 ms | p99 ≤ 1.000 ms |
| Percorso completo: errori / 429 / senza letture | 0 % / 0 / 0 | 0 % / 0 / 0 | ≤ 0,5 % / 0 / 0 |
| Sensori | 9.996/min, 0 % errori | 9.999,7/min, 0 % errori | ≥ 9.500/min |
| Esito | 6 criteri su 6 | 5 su 6 (p99 non rispettata) | |

Su Debian l'autoscaler porta il servizio paziente da 2 a 4 repliche, il servizio di previsione a 6 e l'IAM a 4.
Il servizio di previsione da solo è veloce su entrambi (non scrive su disco): la differenza del percorso completo viene, con ogni probabilità (sezione 5.5), dal commit sincrono di ogni pasto
su PostgreSQL, che sul disco rigido aspetta le scritture di primario e standby sullo stesso disco, insieme a etcd e alle letture dei sensori.
Report grezzi: `wrk_internal_20261229-022519Z.txt`, `wrk_fullpath_20261229-022635Z.txt`.

Per confronto, il 28/12 su Debian, prima delle correzioni a rotazione dei pazienti e riscaldamento, il percorso completo aveva p99 tra 2,7 e 9,1 s e fino al 26,8 % di errori.

### 5.3 Test di guasto

Tutti i casi con 900 pazienti in wrk e 100 nella sonda.

| Caso | Windows: attivo / interrotto (s) | Debian: attivo / interrotto (s) | Debian: errori sonda |
|---|---:|---:|---:|
| Pod del servizio di previsione | 6,1 / 0 | 0,9 / 0 | 0/92 |
| Pod del servizio paziente | 6,1 / 0 | 0,8 / 0 | 0/92 |
| Pod dell'IAM | 6,1 / 0 | 0,5 / 0 | 0/92 |
| Primario PostgreSQL | 1,5 / 0,5 | **53,3 / 72,5** | 147/512 |
| Standby PostgreSQL | 10,9 / 0 | 37,2 / 0 | 0/177 |
| Identity store | 8,0 / 7,6 | 17,8 / 18,2 | 27/146 (controllo superato) |
| Coda di ingestione | 7,4 / 0 | 16,4 / 0 | 0/213 (controllo superato) |
| Model repository | 7,3 / 0 | 14,0 / 0 | 0/118 |
| Nodo worker fermato | 82,5 / 82,4 | 59,9 / 119,4 | 239/272 |
| Rolling update (stessa versione) | 17,8 / 0 | 61,4 / 0 | 0/220 |
| **Massimo / media del servizio interrotto** | 82,4 / 9,1 | 119,4 / 21,0 | SLA: 1.800 / 180 |

Lo SLA è rispettato anche su Debian. I tempi più lunghi sono quelli che dipendono dal disco: promozione dello standby (53 s contro 1,5 s), ripartenza dei pod con volume, rolling update.
Per i pod senza volume Debian è più veloce (0,5-0,9 s contro 6,1 s): il "componente attivo" misura quando il nuovo pod è pronto. La causa della differenza non è stata verificata; un'ipotesi è l'avvio dei container più lento sotto WSL2.
Coda: durante il riavvio 249 trasmissioni su 1.776 hanno avuto 502 o 503, e alla fine nessuna serie è incompleta.
Durante il guasto dei componenti con dati il blocco in sicurezza risponde 503: nessuna richiesta viene accettata senza poter essere verificata o salvata.
Report grezzo: `fault_tests_20261229-025904Z.md`.

### 5.4 Conclusione

L'architettura rispetta lo SLA. Il solo criterio non rispettato su Debian (p99 del percorso completo, 1,38 s) dipende con ogni probabilità dal disco di prova e non dal progetto:
con la stessa configurazione del cluster su SSD la p99 è 73 ms. La sezione 5.5 spiega su cosa si basa questa conclusione e che cosa comporta nel cloud. In un'installazione reale primario e standby di PostgreSQL stanno su nodi e dischi diversi, di norma SSD.

### 5.5 Requisiti di storage e implicazioni nel cloud

**Misura.** Scritture sincrone da 8 kB con fdatasync, il metodo che PostgreSQL usa per il WAL (`wal_sync_method = fdatasync`):

| | Windows (SSD NVMe) | Debian (disco rigido) |
|---|---:|---:|
| Operazioni/s | 2.862 (tre prove: 2.757, 2.849, 2.982) | circa 40 |
| Tempo per operazione | 0,35 ms | 24,6 ms |

Su Windows la misura è del 29/12, con `pg_test_fsync` nel pod del primario, sul volume dei dati e con il cluster acceso ma senza carico di prova: comprende quindi il disco virtuale di WSL2.
Il rapporto è di circa 70 volte.

**Che cosa dicono i dati.** Il fattore che conta è con ogni probabilità il supporto fisico, non il sistema operativo:

- il servizio di previsione da solo, che non scrive su disco, è più veloce su Debian (1.592 contro 1.371 richieste/s);
- il percorso completo, che salva ogni pasto con un commit sincrono, è molto più lento su Debian (p99 1.375,6 contro 73,3 ms);
- circa 88 pasti/s, più i sensori, superano le 40 scritture sincrone/s del disco rigido. Il throughput regge perché PostgreSQL può raggruppare più commit in una sola scrittura, ma le richieste aspettano in coda e la p99 sale.

**Limite.** Tra le due prove cambiano insieme il disco e il sistema operativo, quindi la causa è molto probabile ma non isolata.
La prova decisiva è ripetere lo stress test su Debian con i soli dati di PostgreSQL su un supporto veloce: non è stata eseguita.

**Implicazioni in un'installazione cloud:**

1. **Lo storage fa parte dello SLA.** La p99 di 1 s vale solo se il volume di PostgreSQL ha una latenza di scrittura adeguata. In Kubernetes il requisito si esprime con la StorageClass: in kind è `standard` (disco locale del nodo), nel cloud va scelta una classe su SSD con IOPS e latenza garantite, misurate con `pg_test_fsync` prima di andare in produzione.
2. **Aggiungere pod non basta.** L'autoscaler aumenta le repliche dei servizi senza stato, ma tutte scrivono sullo stesso primario. Su Debian il servizio paziente era già a 4 repliche, il massimo, e la p99 non era rispettata.
3. **Durabilità e latenza sono in tensione.** La replica sincrona conferma un pasto solo quando anche lo standby lo ha scritto: protegge i dati, ma ogni commit paga due scritture e un passaggio di rete. Con primario e standby in zone diverse si aggiunge la latenza tra le zone, che in kind non si vede.
4. **Primario e standby vanno su dischi diversi.** In kind condividono il disco anche con etcd: si rallentano a vicenda e un guasto del disco li ferma entrambi. Nel cloud servono volumi separati, su nodi e possibilmente zone diverse.
5. **Lo storage incide anche sul ripristino.** Il guasto del primario ha interrotto il servizio per 72,5 s su Debian e 0,5 s su Windows.
6. **È una scelta di costo.** I volumi con prestazioni garantite costano di più: conviene riservarli a PostgreSQL e usare classi più economiche per backup e model repository, che non sono sul percorso di ogni richiesta.

## 6. Riaddestramento: un challenger uguale sulla media ma migliore sulle ipoglicemie

Il riaddestramento è stato eseguito su Windows (28/12) e su Debian (29/12, `retrain_20261229-031211Z.txt`), con lo stesso risultato.
Prima del riaddestramento il controllo di qualità in servizio segnala un allarme sul champion: accuratezza delle fasce 60,9 % su 92 previsioni, contro il 74,4 % del manifest.

Valori di Debian, 4.658 finestre di test:

| | Champion 1.0.0 | Challenger 1.0.1 |
|---|---:|---:|
| RMSE | 1,0204 mmol/L | 1,0209 mmol/L (differenza −0,0005, IC 95 % [−0,0084; +0,0070]) |
| Accuratezza delle fasce di rischio | 71,64 % | 72,50 % (differenza +0,86 punti, IC 95 % [+0,22; +1,66]) |
| Ipoglicemie riconosciute (234 finestre) | 61 (26,1 %) | 106 (45,3 %) |
| Allarmi di ipoglicemia / di cui falsi | 70 / 9 | 131 / 25 |
| Precisione degli allarmi | 87,1 % | 80,9 % |
| Ipoglicemie riconosciute da uno solo dei due | 1 | 46 (McNemar esatto, p ≈ 7·10⁻¹³) |

Il controllo non lo promuove: richiede che l'RMSE migliori di almeno 0,005 mmol/L con l'intervallo di confidenza, e l'RMSE è uguale.
L'accuratezza e le ipoglicemie entrano nel controllo solo come "non deve peggiorare".
Il challenger però riconosce 45 ipoglicemie in più al prezzo di 16 falsi allarmi in più, e la differenza non è dovuta al caso.
L'RMSE è una media dominata dalle letture in fascia normale, dove un errore conta poco; sulle ipoglicemie conta molto di più.

Scelta: il controllo automatico resta prudente e promuove da solo solo i miglioramenti netti; i casi come questo vanno all'amministratore,
che vede nel manifest firmato anche i falsi allarmi, la precisione degli allarmi e il test di McNemar (informazioni aggiunte il 29/12, non usate dal controllo)
e può forzare la promozione con una motivazione scritta, che resta nel log del repository.

Limiti di queste misure: le finestre consecutive dello stesso episodio non sono indipendenti, quindi gli intervalli di confidenza e il p-value sono ottimistici;
con il 45 % il modello perde ancora più della metà delle ipoglicemie a 30 minuti, quindi le previsioni restano un aiuto e non sostituiscono gli allarmi del sensore.
Un controllo che promuova anche un modello non peggiore sulla media e migliore su una metrica clinica è un possibile sviluppo.

## 7. Promozione e rollback del modello sotto carico (Debian, 29/12)

Il caso `rolling-update` dei test di guasto ora fa ciò che descrive `k8s_sla.tex`: promuove la versione in attesa nel model repository,
esegue il rolling update, poi torna alla versione precedente con il rollback e un secondo rolling update, con wrk, sensori e sonda in funzione.
Una versione che non ha superato il controllo è promossa solo con una motivazione (`make fault-tests CASES=rolling-update REASON="..."`).

| Passo | Durata | Versione servita dai 3 pod dopo il passo |
|---|---:|---|
| Promozione forzata 1.0.0 → 1.0.1 e rolling update | 90,5 s | 1.0.1, 1.0.1, 1.0.1 |
| Rollback 1.0.1 → 1.0.0 e rolling update | 48,7 s | 1.0.0, 1.0.0, 1.0.0 |

Servizio interrotto 0 s; sonda 0 errori su 404; wrk 1 risposta non 2xx su 6.066 (6.065 previsioni); sensori 3.377 trasmissioni, tutte accettate.
Il log del repository registra la promozione come forzata, con la motivazione, e il rollback.
Report grezzo: `fault_tests_20261229-033021Z.md`.

## 8. Differenze tra documenti e prove

Le prime due restano nel testo dei documenti, che è congelato: sono dettagli del metodo di prova, spiegati qui.

1. **Pasti al minuto per paziente** (`k8s_sla.tex`, "Stress test"): il testo dice 5 pasti al minuto su 1.000 pazienti. Lo script usa circa 88 richieste/s su 950 pazienti (uno su venti è riservato alle richieste ripetute da wrk), cioè circa 5,6 al minuto: sempre sotto il limite di 6.
2. **Nodo worker fermato** (`k8s_sla.tex`, "Fault tests"): il testo prevede che identity store e coda tornino sull'altro nodo "within about a minute". Misurato: 82,5 s (Windows) e 59,9 s (Debian, 29/12; 71-77 s nelle prove del 28/12). Il tempo dipende da quando Kubernetes dichiara il nodo non raggiungibile e sposta i pod, non dal disco.
3. ~~**Rolling update**~~: risolto il 29/12, il test ora promuove una nuova versione del modello e la riporta indietro (sezione 7).

## 9. Non provato

- Uso manuale del portale dal browser durante i test di carico.
- Stress test su Debian con i dati di PostgreSQL su un supporto veloce, per isolare l'effetto del disco (sezione 5.5).
