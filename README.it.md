# Photocatalog

*[Read this README in English](README.md)*

Strumento locale per catalogare foto: scansiona una cartella, ed estrae per ogni immagine:

- **Tag descrittivi** generati da un modello vision locale via [Ollama](https://ollama.com)
- **Tutti i metadati EXIF**
- **Colore dominante** (analisi cromatica dei pixel)

I dati vengono salvati in un catalogo SQLite locale, consultabile tramite un piccolo viewer web.

I file RAW di Sony (`.ARW`), Canon (`.CR2`/`.CR3`), Nikon (`.NEF`) e Fujifilm (`.RAF`) sono supportati tramite il **JPEG di anteprima incorporato** (estratto con [rawpy](https://github.com/letmaik/rawpy)/LibRaw) — nessuna demosaicizzazione completa, quindi è veloce e non richiede setup aggiuntivo. L'EXIF viene letto dal file RAW stesso quando possibile, altrimenti dai metadati dell'anteprima; le dimensioni dell'immagine riflettono la vera risoluzione del sensore.

## Screenshot

| La libreria: date, foto, filtri | Una foto: tag, selezioni, colori, EXIF |
| --- | --- |
| ![La libreria: date, foto, filtri](docs/screenshot-grid.it.jpg) | ![Una foto: tag, selezioni, colori, EXIF](docs/screenshot-detail.it.jpg) |
| **Una selezione salvata** | **I burst** |
| ![Una selezione salvata](docs/screenshot-selection.it.jpg) | ![I burst](docs/screenshot-bursts.it.jpg) |

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .              # oppure: pip install -e ".[heic]" per le foto iPhone HEIC
ollama pull gemma3:4b         # modello vision di default (il più veloce tra quelli misurati)
```

Se `gemma3:4b` non è scaricato ma ne hai un altro tra quelli noti (`qwen3-vl:8b-instruct`, `qwen3-vl:8b`), la scansione usa il più veloce di quelli e lo dice, invece di fermarsi; un modello indicato nel file delle impostazioni non viene mai sostituito.

## Uso

```bash
photocatalog scan ~/Pictures/Vacanze     # scansiona una cartella e aggiorna il catalogo (--no-tag: solo catalogo, senza modello)
photocatalog                              # avvia il viewer e lo apre nel browser (se è già avviato, lo apre soltanto)
photocatalog serve                        # avvia il viewer su http://127.0.0.1:8765 (con --open apre anche il browser)
photocatalog stop                         # lo ferma (o premi «Ferma il viewer» nella pagina)
photocatalog serve --allow-host NOME      # dietro un proxy (es. `tailscale serve`): accetta NOME, le azioni sul Mac restano rifiutate
photocatalog stats                        # statistiche sul catalogo
photocatalog paths                        # dove stanno impostazioni, catalogo, miniature e log
photocatalog prune                        # rimuove le voci di file non più esistenti (prima fa il backup)
photocatalog compact                      # toglie i blob EXIF inutili dalle voci vecchie e riduce il DB (prima fa il backup)
photocatalog bursts detect [--gap S] [--apply]  # trova i burst (scatti della stessa fotocamera a pochi secondi) dall'ora EXIF e dal nome dei file; prova a secco di default
photocatalog bursts clear                  # dimentica i burst (prima fa il backup)
photocatalog removed [--release PERCORSO] # foto tolte dal catalogo con il file lasciato; le fa rivedere a uno scan
photocatalog tags consolidate [--apply]   # unisce varianti di plurale/sinonimi/grafia dei tag (di default simula soltanto)
photocatalog tags merge a b --into c      # unisce tag specifici in uno solo
photocatalog dates infer [--apply]        # deduce una data per le foto che non ne hanno; prova a secco di default
photocatalog dates clear                  # dimentica le date dedotte
photocatalog provider setup               # tagga con un servizio remoto (vedi sotto; anche status, guide, forget)
```

`serve` stampa ogni passo (apertura del catalogo, avvio, poi `READY … open http://127.0.0.1:8765/`) e si rifiuta di partire, spiegando perché, se la porta è già occupata. La porta predefinita è 8765, non 5000: su macOS il ricevitore AirPlay usa la 5000 e risponde `403 Forbidden` su IPv6, quindi `http://localhost:5000` non funziona nemmeno con questo server attivo su `127.0.0.1`. Il viewer non ha un login ed espone i percorsi delle tue foto, quindi ascolta solo su questo computer: `--host` accetta `127.0.0.1`, `::1` o `localhost` e rifiuta qualsiasi altro valore.

**Fermarlo:** premi **Ferma il viewer** in alto in qualsiasi pagina, lancia `photocatalog stop` (con `--port` se hai cambiato porta), oppure premi Ctrl+C nel terminale dove gira. Se è in corso uno scan avviato dal browser, viene fermato anche quello (la pagina chiede conferma): le foto già analizzate sono salvate, quella in lavorazione resta da fare. Funzionano solo da questo computer. Un viewer avviato prima di questa funzione non ha il comando: quello va terminato dal suo processo.

Il catalogo, le thumbnail e i log vivono fuori dal repository, nella tua cartella dati (vedi [Impostazioni](#impostazioni)). Lo scan è incrementale e ripartibile: ri-lanciare `scan` sulla stessa cartella salta i file invariati e riprende il tagging da dove interrotto. I file spostati o rinominati mantengono i tag (un disco rimontato con un altro nome, es. `Untitled 1`, viene riconosciuto da nome/dimensione/data senza rileggere ogni file), le copie identiche di un file vengono catalogate a parte (riusando i tag dell'originale senza ritaggarle) e un'immagine corrotta viene saltata con un avviso invece di interrompere lo scan. Se Ollama non è raggiungibile o il modello non è stato scaricato, il tagging si ferma subito e le immagini restano in attesa (*non* vengono segnate come errore). `scan --prune` rimuove solo le voci sotto la cartella scansionata; usa `photocatalog prune` per controllare tutto il catalogo.

### Occuparsi del catalogo dal browser

La pagina **Manutenzione** (`/maintenance`) mostra cosa contiene il catalogo (foto, peso del file, schema, spazio libero sul disco), le statistiche che stampa `photocatalog stats` e due cose per cui prima serviva il terminale:

- **Compatta il catalogo**: «Vedi cosa cambierebbe» legge tutto il catalogo senza scrivere niente; poi «Compatta ora» fa prima una copia di sicurezza, toglie i dati EXIF che nessuno usa e restituisce lo spazio al disco. Rifiuta se non c'è posto per la copia e per il file riscritto, e mentre una scansione è in corso.
- **Copie di sicurezza**: i file `.bak` che ogni operazione rischiosa lascia accanto al catalogo, con data, operazione che le ha precedute e peso. Puoi eliminare quelle che scegli, o tutte tranne le 3 più recenti, dopo una pagina di conferma. Non vengono mai eliminate da sole e una copia eliminata non va nel Cestino.

Da un altro dispositivo (dietro `--allow-host`) la pagina è solo da leggere. **Ripristinare** una copia e **ripulire** le foto mancanti non sono ancora nel viewer: il ripristino scarta tutto ciò che è stato fatto dopo la copia (ferma il viewer e sostituisci il file a mano), e la pulizia toglierebbe dal catalogo un intero disco scollegato finché non ci sono i volumi offline.

### Scansionare dal browser

Il viewer ha una pagina **"+ Scansiona"** (`/scan`) con un browser di cartelle (scorciatoie per Home/Scrivania/Immagini/Documenti/`/Volumes`, più un campo per il percorso) per scegliere una cartella e avviare uno scan senza toccare il terminale. Il modello si sceglie da un elenco di quelli che Ollama ha scaricato (quelli che non leggono immagini sono separati); se il predefinito non è scaricato, o Ollama non risponde, la pagina lo dice e spiega come rimediare, e il nome del modello si può ancora scrivere. La pagina si apre sulla cartella e sul modello dell'ultimo scan. Lo scan gira in un thread in background sul server e la pagina mostra il progresso live (file visti, taggati, errori) via polling finché non finisce — non serve tenere la scheda aperta, `photocatalog stats` o un refresh di `/scan` mostrano lo stesso stato. Solo uno scan alla volta, e mentre è in corso compare un pulsante **"Ferma lo scan in corso"** per interromperlo (si ferma al prossimo file, quindi può richiedere un po' se sta taggando — fino al timeout della richiesta al modello). Avviare uno scan su un percorso molto superficiale (come `/` o `/Users`) chiede prima conferma, perché potrebbe significare scansionare l'intero disco.

### Configurazione e primo avvio

La pagina **Configurazione** (`/setup`, il link «Configurazione» nel menu di ogni pagina, così una scelta si può cambiare quando vuoi; la pagina di scansione e un catalogo vuoto la indicano anche finché non hai scelto) chiede dove vengono taggate le foto e fa la parte che prima richiedeva il terminale. Legge la memoria di questo computer e chiede a Ollama se risponde e cosa ha, poi propone quattro scelte: **Ollama su questo computer** (suggerisce `gemma3:4b`, il modello noto più veloce, e nomina anche il più ricco e lento `qwen3-vl:8b-instruct` quando ci sono circa 16 GB o più; un computer con meno di circa 8 GB lo sente dire), con un pulsante **Scarica** e una barra di avanzamento quando il modello manca; **Ollama su un altro computer** (scrivi l'indirizzo, ad esempio `http://192.168.1.20:11434`, e provalo); **un servizio remoto**, che per ora si attiva da terminale (`photocatalog provider guide`, poi `provider setup`), dove vedi cosa viene inviato e dai il consenso; e **nessun tagging**, dopo il quale la pagina di scansione lascia vuota la casella «Tagga le foto con il modello» (le foto vengono catalogate e restano da taggare). I secondi a foto che mostra sono stati misurati sul Mac da 32 GB dell'autore: la scansione misura il tuo computer prima di chiedere di continuare. Si possono scaricare solo i modelli che il programma conosce, e solo dal browser di questo stesso computer; anche la scelta si può salvare solo da lì, così chi raggiunge il viewer attraverso un proxy (`serve --allow-host`) può leggere la pagina ma non cambiare dove vanno le foto. La scelta è salvata in `setup.json` nella cartella dati, non nel tuo file di impostazioni: un programma non riscrive un file scritto da te, e il file di impostazioni vince comunque per ogni valore che contiene.

### App di avvio per macOS

Per avviare il viewer con un doppio click invece che dal terminale:

```bash
scripts/build_macos_app.sh                 # installa Photocatalog.app in /Applications
scripts/build_macos_app.sh "$HOME/Applications"   # oppure qualsiasi destinazione scrivibile
```

L'app avvia `photocatalog serve` sul catalogo di default se non è già in esecuzione, poi apre `http://127.0.0.1:8765` nel browser predefinito. Non ha una finestra propria (`LSUIElement`), quindi si avvia e si toglie di mezzo.

### Attività: lo scan in corso, da qualsiasi pagina

Il pulsante **Attività** in alto a destra su ogni pagina apre un pannello sopra quello che stai guardando (il catalogo, una foto, le cartelle): cartella, modello, fase e conteggi dello scan in corso, o dell'ultimo di questa sessione, con **Ferma** finché gira. Dopo uno stop, un errore o la fine, il pannello offre **Riprendi** / **Scansiona di nuovo** (stessa cartella, stesso modello, un clic) e un link che apre la pagina di scansione su quella cartella e quel modello. Mentre uno scan gira il pulsante stesso mostra fase e tempo. Uno scan avviato da CLI è un processo separato e qui non compare; solo quelli avviati dal browser. L'ultimo scan resta ricordato finché il viewer non viene fermato.

### Aprire l'originale

La pagina di dettaglio ha i pulsanti **Apri** (l'app predefinita del file, es. Anteprima o Lightroom per i RAW) e **Mostra nel Finder**. Agiscono sulla macchina che esegue il viewer, quindi rispondono solo a richieste da quella macchina.

### Rimuovere e modificare una foto

La pagina di dettaglio ha una sezione **Gestisci**.

- **Rimuovi dal catalogo** toglie la foto dal catalogo e lascia il file com'è. Le scansioni successive saltano quel percorso, quindi non torna; `photocatalog removed` elenca queste foto e `photocatalog removed --release PERCORSO` (o `--release-all`) le fa rivedere alle scansioni. È sempre disponibile.
- **Seleziona** (pulsante nella barra sotto le foto, con o senza filtri) permette di spuntare più foto, «seleziona questa pagina» o «seleziona tutti gli N risultati» dei filtri attuali, e di **rimuoverle dal catalogo** in un colpo solo: i file non vengono mai toccati. Una pagina mostra prima il numero e chiede conferma (sopra le 50 foto anche una casella da spuntare); prima di rimuovere il catalogo viene copiato (si tengono le ultime 3 di queste copie, le più vecchie vengono cancellate) e durante una scansione non succede niente. La selezione vive solo nella pagina.
- **Sposta il file nel cestino** mette l'originale nel cestino del sistema (da lì lo puoi recuperare) e toglie la foto dal catalogo. Non cancella mai per sempre: se il cestino non è disponibile (alcuni dischi di rete non ce l'hanno) non succede niente.
- **Modifica data e tag** scrive la data di scatto (EXIF) e i tag (come parole chiave XMP) nel JPEG *e* nel catalogo insieme. Prima vedi il prima e il dopo e confermi. L'immagine non viene mai ricodificata: cambia solo l'intestazione davanti ai dati dell'immagine, e il file nuovo viene controllato prima di sostituire il vecchio. RAW, HEIC e altri formati vengono rifiutati; e anche un JPEG i cui metadati non si possono riscrivere senza rischi (la pagina dice perché). Le parole chiave che il file aveva già vengono sostituite dai tag che hai scritto. Non c'è un annulla: si modificano di nuovo i valori. Le etichette e i tag del Finder sul file non vengono mantenuti.

Le ultime due cambiano i tuoi file, quindi sono **spente finché non le accendi** nel file delle impostazioni:

```toml
[files]
allow_changes = true
```

Il viewer accetta queste richieste solo dalla macchina su cui gira, e solo se la pagina è stata raggiunta come `localhost` o `127.0.0.1`. Uno scan, il tagging e gli altri comandi non modificano mai i tuoi file.

### Selezioni

Le **Selezioni** (il link «Selezioni» nell'intestazione) sono liste di foto con un nome e un ordine, salvate: un «edit» da consegnare, una selezione per un portfolio. Nella griglia spunta le foto (o «seleziona tutti gli N risultati») e scegli **Aggiungi** con una selezione esistente o «Nuova selezione…» e un nome; anche la pagina di una foto ha il modulo «Aggiungi a una selezione» e elenca le selezioni in cui si trova. La pagina di una selezione mostra le foto in ordine, con le frecce per spostarle, «Togli» (la foto esce dalla selezione, mai dal catalogo), nome e nota, **Ordina per** (data di scatto, nome del file, dimensione, data di aggiunta al catalogo, oppure l'ordine in cui le foto sono state aggiunte alla selezione (tenuto per ogni foto, anche per quelle aggiunte insieme; una foto tolta e rimessa con Annulla conta come aggiunta di nuovo), sempre nei due sensi: riscrive l'ordine della selezione, è un passo dello storico e quindi **Annulla** rimette il tuo ordine fatto a mano; le foto senza data vanno in fondo) ed **Esporta…**, che apre la finestra di sistema per scegliere la cartella (macOS, Windows, o `zenity`/`kdialog` su Linux; dove non c'è, la finestra ha un campo in cui scrivere il percorso; finché è aperta la finestra di esportazione non si chiude, e Esc nella finestra, o il suo pulsante, chiude la finestra di sistema) e poi una finestra per confermare e copiare: scrive `01_nome.jpg`, `02_nome.jpg`… nell'ordine della selezione in una cartella che indichi (la cartella scelta, o un percorso completo scritto a mano; si crea solo l'ultima cartella; l'ultima usata viene riproposta), ed è quella cartella che importi in Lightroom o in un altro programma. Legge soltanto gli originali e **non sovrascrive mai**: un file già presente viene segnalato e lasciato com'è, un originale che non si vede viene segnalato, e una copia interrotta a metà non lascia file parziali. Se un disco o una condivisione non è collegato, la finestra lo dice col nome (per la destinazione, o quando gli originali sono tutti su un disco che non c'è) e non copia niente né crea cartelle. La finestra rimanda anche all'elenco in **CSV** (posizione, nome file, percorso, data, camera, tag, in quest'ordine); senza JavaScript la pagina tiene il semplice link CSV e una sezione «Copia i file in una cartella». «Togli» toglie la foto sul posto, senza ricaricare la pagina, così in una selezione lunga non perdi il punto. **Annulla** e **Ripristina** (i pulsanti in cima alla pagina, o Cmd/Ctrl+Z e Maiusc+Cmd/Ctrl+Z) annullano o rifanno l'ultima cosa fatta alla selezione: foto aggiunte, tolte o spostate. Una sezione **Storico** elenca le ultime 50 azioni (foto aggiunte, tolte, spostate o ordinate; quelle annullate sono barrate) e subito dopo «Aggiungi» nella griglia anche il messaggio ha un pulsante **Annulla**, così un «tutti gli N risultati» fatto per sbaglio si annulla con un clic. Annulla le modifiche all'elenco, mai al catalogo né ai file; rinominare ed eliminare una selezione non sono nello storico. Al primo avvio il catalogo passa allo schema 7 (prima ne viene fatta una copia, `...pre-schema-7`) e le versioni precedenti non lo aprono più. Precedente/successiva su una foto aperta da una selezione seguono il suo ordine. Eliminare una selezione chiede conferma e lascia le foto. Se la destinazione sta dentro una cartella che scansioni, escludila (`[scan] exclude`) o le copie verranno catalogate come foto.

### Tenere piccolo il vocabolario dei tag

Il modello descrive le cose in modo diverso da foto a foto, quindi uno stesso concetto finisce in tanti tag (`banner` / `banners`, `street_lamp` / `street lamp`, `raised arm` / `arm raised`). `photocatalog tags consolidate` mostra cosa unirebbe e `--apply` lo fa (dopo aver salvato il catalogo accanto come `catalog.db.bak-<data>`): varianti di grafia/underscore, plurali il cui singolare esiste già (`glasses` volutamente non viene unito a `glass`; solo inglese, quindi saltato se la lingua dei tag non lo è), le stesse parole in ordine diverso, i sinonimi che hai elencato in `[tags.aliases]` nel file delle impostazioni (nessuno di default; [`examples/profile-author.toml`](examples/profile-author.toml) contiene la lista di un fotografo, es. `demonstration` → `protest`) e scarti come JSON sfuggito o numeri isolati. Ogni unione viene ricordata in `tag_aliases`, così le scansioni successive usano gli stessi nomi. Su un catalogo reale di 14k foto ha ridotto 4073 tag a 3555.

### Lingua

Nell'header c'è un selettore **IT / EN** — imposta un cookie e ridisegna subito tutta l'interfaccia (nav, filtri, etichette, messaggi d'errore, progresso scan) nella lingua scelta. Se non scegli, l'interfaccia segue `language` nel file delle impostazioni, poi la lingua del browser, poi l'inglese. Le traduzioni vivono in `src/photocatalog/viewer/i18n.py`.

### Impostazioni

Tutto funziona senza file di impostazioni. Per cambiare qualcosa crea `config.toml` nella cartella delle impostazioni (`photocatalog paths` stampa dove si trova e quale cartella dati è in uso):

```toml
language = "it"            # interfaccia: "it" o "en"
page_size = 60
# data_dir = "/Volumes/Veloce/photocatalog"

[tagging]
model = "gemma3:4b"          # il default (il più veloce); "qwen3-vl:8b-instruct" è più lento
ollama_url = "http://localhost:11434/api/chat"   # oppure l'Ollama di un altro computer
timeout_seconds = 600
language = "English"       # la lingua dei tag
# prompt = "..."           # sostituisce del tutto il prompt integrato

[scan]
# Cartelle e file che lo scan salta: un nome vale a qualsiasi profondità, un percorso con "/" parte dalla
# cartella scansionata, "*" e "?" sono jolly, le maiuscole non contano. `scan --exclude PATTERN` ne aggiunge.
# exclude = ["@eaDir", "#recycle", "Exports/web", "*.tmp"]

[files]
# Il viewer può spostare nel cestino il file di una foto e scrivere data e tag in un JPEG, solo se lo accendi
# (vedi «Rimuovere e modificare una foto»). Spento di default.
# allow_changes = true

[tags.aliases]             # sinonimi per `tags consolidate`
"street lamp" = "lamp"

[dates]                    # usato da `dates infer`
# sources = ["filename", "twin", "original", "sequence"]
# filename_patterns = ['IMG_(\d{4})(\d\d)(\d\d)']   # gruppi: anno, mese, giorno
# [dates.cameras]
# "Canon M50" = "Canon EOS M50"

[bursts]                   # usato da `bursts detect` e da ogni scansione
# gap_seconds = 3.0        # scatti della stessa fotocamera a questa distanza al massimo sono un burst
# auto = true              # cerca i burst alla fine di ogni scansione
```

Un'impostazione sbagliata o con il tipo errato è un errore che la nomina: non viene mai ignorata. Dove stanno le cose: la cartella dati è `$PHOTOCATALOG_DATA_DIR` se impostata, altrimenti `data_dir` del file, altrimenti la tua `~/.photocatalog` esistente (un catalogo esistente non viene mai spostato), altrimenti la cartella standard del sistema (`~/Library/Application Support/Photocatalog` su macOS, `%LOCALAPPDATA%\Photocatalog` su Windows, `~/.local/share/photocatalog` su Linux). `PHOTOCATALOG_CONFIG` indica un file di impostazioni altrove. [`examples/profile-author.toml`](examples/profile-author.toml) è la configurazione attorno a cui è nato il progetto.

Il catalogo porta una versione dello schema. Aprirne uno scritto da una versione precedente lo aggiorna da solo, dopo averne salvato una copia accanto (`catalog.db.bak-<data>-pre-schema-N`); uno scritto da una versione *più recente* viene rifiutato senza toccarlo.

### Taggare con un servizio remoto

Di default le foto sono taggate da Ollama, sul tuo computer o su un altro tuo, e non escono dalla tua rete. Per usare invece un servizio che parla l'API chat di OpenAI (OpenAI stesso, oppure LM Studio, vLLM, OpenRouter...), aggiungi al file delle impostazioni:

```toml
[provider]
kind = "openai"
base_url = "https://api.openai.com/v1"
# structured_output = "json_object"   # oppure "none", per i server che rifiutano il "json_schema" di default
# concurrency = 4                      # foto in elaborazione insieme (default 1)
# requests_per_minute = 60             # per restare sotto il limite del servizio
# price_input_per_million = 0.15       # quanto costa il servizio, per mostrare il costo prima della run
# price_output_per_million = 0.60
# currency = "EUR"                     # solo un'etichetta

[tagging]
model = "gpt-4o-mini"    # il nome del modello che quel servizio conosce
```

poi esegui `photocatalog provider setup`. Dice in parole semplici cosa viene inviato (la foto ridotta a 896 px al massimo e ricodificata, più le istruzioni di tagging; mai nome o cartella del file, EXIF o GPS), ti chiede di acconsentire e salva la chiave API nel portachiavi del sistema: mai nel file delle impostazioni né in un log. Il consenso vale solo per quell'indirizzo e, finché non lo dai, non viene inviato nulla. Dove il sistema non ha un portachiavi, salvare la chiave viene rifiutato (niente in chiaro); imposta invece `PHOTOCATALOG_API_KEY` nell'ambiente. Per un server sulla tua rete che non vuole chiave: `photocatalog provider setup --no-key`. `photocatalog provider guide` è una guida breve e indipendente dal servizio con questi passi. `photocatalog provider status` mostra cosa è in uso; `photocatalog provider forget [--url INDIRIZZO]` toglie chiave e consenso. `setup --yes` acconsente senza chiedere e non chiede mai la chiave (usa la variabile d'ambiente). Una chiave salvata per un indirizzo vince sulla variabile d'ambiente. `http://` semplice è accettato solo per il tuo computer o la tua rete, e i reindirizzamenti non vengono mai seguiti: le foto vanno solo all'indirizzo acconsentito. Se il credito dell'account finisce la run si ferma e le foto rimaste restano in attesa. Il servizio decide da sé cosa conserva e quanto costa: leggi le sue regole prima di acconsentire.

Le cartelle escluse non vengono nemmeno aperte, il che conta su un NAS le cui cartelle di sistema contengono migliaia di miniature. Le foto catalogate prima di scrivere un pattern restano finché non esegui `photocatalog scan CARTELLA --prune`, che ora rimuove le voci mancanti **e** quelle escluse sotto quella cartella (dopo aver salvato una copia del catalogo).

### Tempo e costo prima del tagging

`photocatalog scan CARTELLA` tagga le prime 3 foto, poi ti dice quanto richiederà e costerà il resto e chiede conferma prima di proseguire:

```
Before the rest:
  provider:   OpenAI-compatible server at https://… (photos are sent there)
  model:      …
  photos:     1,234 still to tag
  speed:      4.2 s per photo, measured on 3 photos just tagged
  total time: about 1h26m
  cost:       about 1.84 USD (1,100 in + 60 out tokens per photo on average)
Continue? [y/N]
```

La velocità è misurata su questo computer con questo provider (la mediana delle 3, così un modello che si sta caricando in memoria non gonfia la stima); il costo è dato dai token che il servizio dichiara per il prezzo che hai inserito, e dice «unknown» se non ne hai inserito uno. A fine run stampa il tempo reale accanto alla stima. Con un servizio remoto chiede prima che le prime 3 foto partano (quale servizio, quante) e di nuovo quando conosce il costo; in uno script un modello locale parte senza chiedere e un servizio remoto richiede `--yes`, anche per una run di due foto. Le foto escluse dai tuoi pattern `exclude` non vengono mai taggate, anche se erano state catalogate prima. Il limite `requests_per_minute` limita anche il tempo mostrato. Il tagging avviato dal browser è rifiutato per un servizio remoto finché il browser non ha questa schermata: usa il terminale.

### La vista libreria: filtri, tag ed export CSV

Il viewer è organizzato come una libreria fotografica: a sinistra il catalogo per tempo (anni, con i mesi dell'anno aperto e i giorni del mese aperto, ognuno col suo conteggio, che segue gli altri filtri), al centro le foto, a destra i filtri in sezioni richiudibili, e sotto le foto una barra con il conteggio, le pagine, un cursore per la dimensione delle miniature (lo ricorda il browser) e l'export CSV. I tag si scelgono in un campo di ricerca (scrivi, vedi i tag che corrispondono con quante foto hanno, ne scegli uno); un toggle **AND / OR** dice se servono tutti i tag scelti o almeno uno. I tag scelti compaiono come pillole rimuovibili sopra le foto. Aprire una foto e cliccare "Torna al catalogo" ora riporta esattamente alla vista filtrata/paginata di prima, invece di azzerarla.

I campi **da / a** aprono calendari a comparsa: ogni giorno con foto ha un pallino la cui intensità cresce (in scala logaritmica) con il numero di foto, tenendo conto degli altri filtri attivi. Un clic su un giorno riempie il campo, **Azzera** lo svuota; da tastiera le frecce passano da un giorno all'altro, Invio sceglie e Esc chiude il calendario riportando al campo; si può ancora scrivere una data o un mese (`2024-03`).

La sezione **Ordinamento** dei filtri sceglie l'ordine della griglia: data di scatto (dalla più recente o dalla più vecchia), nome del file (A–Z o Z–A, qualunque sia la cartella e maiuscole o minuscole), dimensione (dalla più grande o dalla più piccola) o quando la foto è stata aggiunta al catalogo. È una sola scelta nell'indirizzo (`?sort=name-asc`), mantenuta dai filtri, dalle pagine e dall'albero delle date. Le foto senza data stanno sempre in fondo nell'ordine per data, in entrambe le direzioni. L'esportazione CSV segue lo stesso ordine, come **Precedente** / **Successiva** nella pagina di una foto. Un ordinamento non è un filtro: non restringe niente (quindi «Rimuovi dal catalogo» su tutti i risultati avvisa comunque che è tutto il catalogo). Ogni ordine è un indice del catalogo, costruito la prima volta che questa versione apre un catalogo (circa 10 MB per 50.000 foto), quindi cambiarlo non costa niente.

Un filtro **formato** (JPG, ARW, PNG, ...: i formati che il catalogo ha, i più usati per primi) sceglie le foto dall'estensione del file, maiuscole o minuscole; `jpg` e `jpeg` contano come uno. Lavora sull'estensione e non sul formato che la libreria di immagini riporta (un JPEG di fotocamera risulta MPO, che nel nome del file nessuno vede), quindi quello che scegli è quello che vedi nel Finder. Si combina con tutti gli altri filtri, e l'esportazione CSV e la modalità Seleziona lo seguono (`?format=arw`).

Nella pagina di una foto, **Precedente** e **Successiva** (o le frecce sinistra e destra) scorrono le foto nell'ordine della griglia da cui vieni, con gli stessi filtri, con «12 di 345» per dire dove sei; **Torna al catalogo** riporta alla pagina della griglia che contiene la foto a cui sei arrivato. Se la apri da un burst, scorrono solo quel burst.

Un filtro **orientamento** (orizzontale / verticale / quadrata) usa la foto *come viene mostrata*: larghezza e altezza salvate sono i pixel grezzi (il sensore, per i RAW), quindi viene applicato il tag EXIF Orientation (una macchina tenuta in verticale salva pixel orizzontali). I cataloghi di versioni precedenti ricevono la nuova colonna al primo avvio, calcolata da dati già salvati, senza toccare i file.

Il pulsante **Esporta CSV** nella barra sotto le foto scarica tutte le immagini che corrispondono ai *filtri correnti* (non solo la pagina visibile) in un CSV: nome file, percorso, dimensioni, formato, peso, camera/obiettivo/data/GPS dall'EXIF, colore dominante, tag, e l'EXIF grezzo completo in JSON.

### Tastiera, lettori di schermo, chiaro e scuro

Il viewer punta al livello AA delle WCAG 2.2. Ogni pagina si usa con la sola tastiera: il primo Tab offre «Vai al contenuto», «Vai alle foto» e «Vai ai filtri», il focus è sempre visibile, ogni controllo e ogni link a una foto ha un nome leggibile da un lettore di schermo, e gli errori dicono cosa è successo e cosa fare, con il dettaglio tecnico ripiegato. Segue l'impostazione chiaro/scuro del sistema e smette di animare se il sistema chiede meno movimento. Controlli automatici girano su ogni pagina nelle due lingue (struttura, nomi, contrasto); **non ancora fatti:** una prova con un lettore di schermo vero e un test con persone che non l'hanno scritto. Risultati e checklist sono in [docs/ux-review.md](docs/ux-review.md).

### Sfogliare per cartelle

La pagina **Cartelle** (`/folders`, nel menu in alto e dal link "Sfoglia per cartelle" della griglia) mostra il catalogo come cartelle per tempo: anni, poi mesi, poi giorni, ognuna una scheda con una foto di copertina e il conteggio, più un percorso (`Cartelle › 2024 › Marzo 2024`) per risalire. Un giorno apre la solita griglia filtrata su quel giorno; ogni livello ha anche "Vedi tutte come griglia". Gli stessi filtri sono a destra, quindi camera, orientamento, colore, tag e ricerca restringono quali cartelle esistono e i loro conteggi. Una griglia filtrata di centinaia di pagine diventa poche decine di cartelle.

Le foto il cui EXIF non ha una data utilizzabile non si perdono: stanno in una cartella **Senza data** al livello più alto, che apre la griglia con un filtro "Senza data" rimovibile (`?nodate=1`, rispettato anche dall'export CSV). Per ora il raggruppamento è solo per tempo; la pagina è fatta in modo che altri raggruppamenti (per esempio per gruppi di tag) si possano aggiungere accanto.

### Dedurre la data delle foto che non ne hanno

Alcuni file non hanno nessuna data: un'esportazione o un'app di messaggistica ha tolto l'EXIF (in un catalogo reale, circa il 19% delle foto). La data di modifica non aiuta: una copia o una sincronizzazione la imposta al giorno della copia (lì, circa 9000 file condividevano tre soli giorni), quindi non viene mai usata di proposito. `photocatalog dates infer` cerca invece indizi e stampa quante foto data ogni fonte (prova a secco, a meno di `--apply`, che prima fa il backup del catalogo):

- **filename**: il nome contiene una data valida (`2020-06-18_20-05-09.jpg`, `IMG_20201105_205700.jpg`). `GGMMAAAA` non viene letto, perché non si distingue da `MMGGAAAA`.
- **twin**: un'altra foto del catalogo ha lo stesso nome e la stessa forma (senza badare alla rotazione), scattata con la stessa camera. "Stessa camera" è il modello su cui concorda la maggior parte delle foto datate sotto la cartella più vicina, perché i contatori delle macchine ripartono (`_DSC0560` esiste una volta ogni 10000 scatti) e due corpi macchina possono avere lo stesso prefisso. Il comando stampa anche quanto spesso questa regola indovina, provata sulle foto di cui la data è nota.
- **original**: con `--originals CARTELLA...`, gli originali con quel nome in cartelle che *non* sono nel catalogo (per esempio i RAW da cui è stata fatta un'esportazione senza metadati). Si leggono solo i file il cui nome corrisponde a una foto senza data, e solo per data e modello di camera; nel catalogo non viene aggiunto niente.
- **sequence**: non serve una foto con lo stesso nome, solo il numero di scatto: cade tra due scatti datati della stessa camera fatti lo stesso giorno, e un contatore cresce soltanto, quindi è stata scattata quel giorno. Data le esportazioni di cui il RAW non esiste più. `--max-gap GIORNI` accetta anche vicini distanti fino a quei giorni e prende il giorno del più vicino (può sbagliare di altrettanto).

Per una cartella senza foto datate da cui imparare la camera (una cartella di export) dillo tu: `--camera "Canon M50=Canon EOS M50"` (ripetibile; oppure `[dates.cameras]` nelle impostazioni). Nomi di file nel tuo stile: `filename_patterns` nelle impostazioni.

Una deduzione non sostituisce mai l'EXIF: va in `date_inferred` con `date_source` che dice come è stata trovata, e se due fonti discordano vince la più affidabile. Il viewer mette queste foto sotto la data dedotta (cartelle, filtri da/a, calendario), la pagina della foto dice che la data è dedotta e da dove, un filtro **data dedotta** (`?inferred=1`, proposto dalla pagina Cartelle con il suo conteggio) elenca solo quelle, e l'export CSV ha entrambe le colonne. Le foto senza né data né deduzione restano nella cartella **Senza data**. `photocatalog dates clear [--source S]` dimentica le deduzioni; le date vere non vengono mai toccate, e rileggere un file modificato scarta la deduzione fatta per quello vecchio.

### Burst

Un burst è un insieme di due o più scatti della stessa fotocamera a pochi secondi l'uno dall'altro. `photocatalog bursts detect` li trova **senza leggere nessuna immagine**, quindi funziona anche con il disco o il NAS scollegato: raggruppa le foto per modello di fotocamera e ora EXIF (il RAW e il JPEG di uno scatto, con lo stesso nome file e lo stesso secondo, contano come uno scatto solo; una fotocamera scrive secondi interi, quindi i fotogrammi di un burst veloce ne condividono uno e si distinguono dal nome del file) (un'esportazione o una copia con il nome dell'originale più un suffisso, come `IMG_0001-Edit.jpg` o `IMG_0001 copy.jpg`, viene unita allo scatto dell'originale) e concatena gli scatti distanti al massimo 3 secondi (`--gap`, o `[bursts] gap_seconds`). Stampa quanti burst e di che dimensione, e i più grandi; con `--apply` salva un numero di burst su ogni foto (prima fa il backup del catalogo). Ogni scansione, da terminale o dal browser, li aggiorna da sola (`[bursts] auto = false` lo disattiva); scrive solo il numero derivato, solo dove è cambiato, quindi non fa backup.

Il viewer ha una pagina **Burst**: un blocco per burst con gli scatti affiancati, il tipo di file di ciascuno (una coppia RAW+JPEG è uno scatto) e quello che dice l'EXIF (tempo, diaframma, ISO), con un avviso quando il tempo è più lento di 1 / la lunghezza focale (l'equivalente a 35 mm se il file ce l'ha; altrimenti l'avviso può mancare su una foto con sensore ridotto), la vecchia regola pratica per il mosso. È un indizio, non un verdetto: **il software non sceglie il fotogramma migliore**, lo scegli tu. «Apri questi scatti nella griglia» mostra solo quel burst, dove **Seleziona** permette di spuntare quelli da togliere dal catalogo. La griglia ha anche un menu **Burst** nel pannello dei filtri: tutte le foto, **solo foto in burst** (`?burst=1`) o **solo foto non in burst** (`?burst=none`); `?burst=N` è un burst solo. Le ultime due dividono il catalogo in due e, come ogni filtro, si combinano con gli altri (formato, date, tag, camera) e con Seleziona: «tutti gli ARW di un periodo che non sono in un burst» è un filtro più «seleziona tutti gli N risultati» e **Aggiungi** a una selezione (una foto già presente resta al suo posto ed è contata come già presente). `photocatalog bursts clear` li dimentica; nient'altro viene toccato.

### Log e telemetria sui tempi

Mentre `photocatalog scan` gira, l'avanzamento viene stampato nel terminale: quanti file sono stati trovati, poi un aggiornamento ogni 5 secondi durante la scansione della cartella (`1200/9000 files (…)`) e una riga per ogni immagine taggata con la sua posizione e il tempo stimato (`[12/340] tagged IMG_0012.jpg in 16.2s (ETA 1h25m, …)`).

Ogni esecuzione (CLI o avviata dal browser) scrive log **sia sul terminale che su un file rotante** nella cartella `logs` della tua cartella dati (`photocatalog.log`) (5MB × 3 backup) — inizio/fine scan, risultato di ogni tagging, file saltati ed errori, tutti con timestamp. Il riepilogo della CLI (`Scanning ...`, `X tagged, Y errors`) resta com'è; il file di log ha la traccia completa per-file, anche per gli scan avviati dal browser, che prima non avevano alcun output visibile da nessuna parte.

La durata di ogni tentativo di tagging viene registrata per modello nel DB del catalogo. Questo alimenta:
- **Stato live**: il badge in alto a destra e il pannello di progresso su `/scan` mostrano il tempo trascorso e la velocità media di questo scan (s/immagine) mentre è in corso.
- **`photocatalog stats`** e la **pagina `/scan`**: una tabella "velocità media per modello" (riuscite/totali e media secondi/immagine) costruita sullo storico completo — utile per confrontare ad esempio `qwen3-vl:8b` vs `qwen3-vl:30b` su questa macchina.

## Sviluppo

```bash
pip install -e ".[dev]"
pytest
```

## Limiti noti

- Per i file RAW viene usata solo l'anteprima incorporata, non i dati reali del sensore — tag, colore dominante e thumbnail riflettono il JPEG generato dalla fotocamera, non uno sviluppo RAW completo.
- Altri formati RAW oltre ARW/CR2/CR3/NEF/RAF potrebbero funzionare se supportati da LibRaw, ma non sono testati.
- Le foto HEIC/HEIF richiedono l'extra `pillow-heif`; i file `.heic`/`.heif` vengono letti automaticamente una volta installato.
- Il tagging via Ollama è sequenziale (nessuna concorrenza sulla singola istanza del modello locale) — questo significa anche che uno scan da CLI e uno avviato dal browser, se eseguiti insieme, si mettono in coda a vicenda lato Ollama, semplicemente rallentando.

## Sviluppi futuri

- Esportare i tag di molte foto come parole chiave IPTC/XMP per Adobe Lightroom (oggi: un JPEG alla volta, con **Modifica data e tag**).
- Aprire le foto selezionate con un'altra app, o eseguirci sopra un comando a scelta (conversione, esportazione). Rimuoverle dal catalogo, salvarle come **selezione**, esportarla in CSV e copiarne i file si può già fare. Fare qualunque cosa ai *file* in blocco richiederebbe prima un backup e una conferma più forte della regola «una foto alla volta» di INV-2 (vedi D-18).
- Cliccare il colore dominante di una foto per filtrare la griglia su quel colore (la griglia mostrava quel colore come un pallino su ogni foto, che non faceva niente; è stato tolto).
